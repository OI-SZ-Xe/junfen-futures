# 文件路径: backend/app/services/trade.py
# 用途: 下单校验 + 撮合（市价立即成交 / 限价挂单），以及杠杆分级与纯资金计算。
#
# 设计说明（设计文档 8.1 下单 / 6.1 杠杆分级 / 6.2 手续费 / 6.4 数量 / 6.5 订单类型）
# ------------------------------------------------------------------
# 【纯资金与杠杆分级】（文字版 6.1）
#   纯资金 = 账户余额 − 贷款本金 − 未还利息 − 浮盈
#   0      ~ 99999   → 杠杆 0 ~ 100
#   100000 ~ 499999  → 杠杆 0 ~ 500
#   500000 及以上    → 杠杆 0 ~ 1000
#   「还款后纯资金降到门槛以下，杠杆上限立刻降，但已有高杠杆持仓不动」——
#   因此杠杆只在**下单时**校验，本模块不做任何存量持仓的强制降杠杆。
#
# 【手续费】（文字版 6.2）
#   费率万分之一（0.0001），按成交金额收，成交金额 = 价格 × 数量 × 合约乘数，
#   合约乘数为 1。开仓收一次，平仓收一次（平仓那次在 position.close_position 里收）。
#
# 【盈亏与手续费分开】（文字版 6.3）
#   「手续费和滑点不计入盈亏，单独显示」→ 本模块把 fee 单独返回，不并入 pnl。
#
# 【数量】（文字版 6.4）
#   1 手 = 1 币，最小 1 手；大于 1 手允许小数（如 2.5 手）。
#
# 【订单类型】（文字版 6.5）
#   市价单立即按当前价成交；限价单挂单等待，有效期 3 分钟。
#
# 【事务边界（重要）】
#   本模块只 flush，不 commit。事务由调用方（API 层 / 定时任务）掌控，
#   这样「爆仓强平」这类多步操作才能整体原子提交，不会出现平了仓却没记结算的中间态。
#
# 【与设计文档伪代码的两处偏差（均已确认或标注）】
#   1) 伪代码的 get_max_leverage 只返回上限；本实现返回完整区间 (min, max)，
#      因为文字版明确写了「杠杆用滑动条选择，范围是零到当前上限」——下限是 0。
#   2) 伪代码 `margin = price * quantity / leverage` 在 leverage=0 时会除零异常。
#      本实现对 leverage=0 按 effective_leverage=1 处理（即「不加杠杆、全额保证金」），
#      ⚠️ 这是设计文档未定义、由本实现补充的规则，见 ZERO_LEVERAGE_EFFECTIVE 注释。

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal
from typing import Any, Dict, Optional, Sequence

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.exceptions import (
    AppException,
    ErrorCode,
    InsufficientMarginError,
    InvalidPriceError,
    InvalidQuantityError,
    LeverageExceededError,
    PermissionDeniedError,
    SymbolNotFoundError,
    UserBannedError,
)
from app.models.base import LoanStatus, OrderSide, OrderStatus, OrderType, PositionSide, PositionStatus
from app.models.loan import Loan
from app.models.order import Order
from app.models.position import Position
from app.models.trade import Trade
from app.models.user import User
from app.services.achievement import (
    EVENT_LEVERAGE,
    safe_check_achievements,
)
from app.services.engine.base import to_decimal
from app.services.engine.symbols import SYMBOLS
from app.services.position import (
    MIN_QUANTITY,
    fetch_open_positions,
    fee_rate,
    get_current_price,
    money,
    now_utc,
    total_unrealized_pnl,
)

__all__ = [
    "LEVERAGE_TIERS",
    "MAX_LEVERAGE",
    "MIN_LEVERAGE",
    "LIMIT_ORDER_TTL_S",
    "ZERO_LEVERAGE_EFFECTIVE",
    "OrderResult",
    "get_active_loan",
    "get_total_debt",
    "get_leverage_max",
    "get_leverage_range",
    "validate_leverage",
    "effective_leverage",
    "validate_quantity",
    "compute_margin",
    "compute_fee",
    "get_pure_capital",
    "place_order",
    "fill_limit_order",
    "order_side_to_position_side",
]

settings = get_settings()

# ===========================================================================
# 杠杆相关常量（文字版 6.1）
# ===========================================================================
# (纯资金下限, 该档位允许的最大杠杆)，按纯资金从高到低排列。
# 用「边界 + 上限」的元组表而不是嵌套 if：写错门槛立刻能在单测里断言出来。
LEVERAGE_TIERS: tuple[tuple[Decimal, int], ...] = (
    (Decimal("500000"), 1000),  # 50 万及以上 → 0 ~ 1000 倍
    (Decimal("100000"), 500),   # 10 万 ~ 499999 → 0 ~ 500 倍
    (Decimal("0"), 100),        # 0 ~ 99999     → 0 ~ 100 倍
)

# 绝对上下限：无论纯资金多少，杠杆都不允许超出 0 ~ 1000
MIN_LEVERAGE: int = 0
MAX_LEVERAGE: int = 1000

# 【杠杆 0 倍的含义】（决策 #1，已确认）
#   leverage=0 时保证金公式 price × quantity ÷ 0 会除零，
#   因此把 0 定义为「不加杠杆」= 等价的 1 倍，保证金 = 全额名义价值。
#   UI 约定：滑块最小值**显示为 0**，但提交给后端的值映射为 1；
#   后端同样接受 0（经本常量归一为 1），两条路径结果一致。
ZERO_LEVERAGE_EFFECTIVE: int = 1

# 限价单有效期 3 分钟（文字版 6.5）。
# ⚠️ 该值尚未接入 core/config.py（.env.example 的「预留参数」区里有 LIMIT_ORDER_TTL_S），
#    等对应参数正式迁入 Settings 后改成 settings.LIMIT_ORDER_TTL_S 即可，调用方无需改动。
LIMIT_ORDER_TTL_S: int = 180


# ===========================================================================
# 贷款查询（纯资金需要）
# ===========================================================================
async def get_active_loan(session: AsyncSession, user_id: int) -> Optional[Loan]:
    """取用户当前未还清的贷款；没有则返回 None。

    业务规则「同一用户同一时刻最多一笔未还清贷款」由 loan service 保证，
    这里仍按 id 倒序取一条，属于防御性写法（万一历史数据里出现两条，取最新的）。
    """
    stmt = (
        select(Loan)
        .where(Loan.user_id == user_id, Loan.status == LoanStatus.ACTIVE)
        .order_by(Loan.id.desc())
        .limit(1)
    )
    result = await session.execute(stmt)
    return result.scalars().first()


async def get_total_debt(session: AsyncSession, user_id: int) -> Decimal:
    """用户总欠款 = 剩余本金 + 未付利息（无贷款则为 0）。"""
    loan = await get_active_loan(session, user_id)
    if loan is None:
        return Decimal("0")
    return money(loan.remaining + loan.interest)


# ===========================================================================
# 杠杆分级
# ===========================================================================
def get_leverage_max(pure_capital: Any) -> int:
    """按纯资金取杠杆**上限**（文字版 6.1）。

    :param pure_capital: 纯资金（可正可负；负数一律按下限档处理，即 100 倍）
    """
    pure = to_decimal(pure_capital)
    for threshold, max_leverage in LEVERAGE_TIERS:
        if pure >= threshold:
            return max_leverage
    return LEVERAGE_TIERS[-1][1]  # 理论上不可达（最后一档门槛是 0）


def get_leverage_range(pure_capital: Any) -> tuple[int, int]:
    """按纯资金取杠杆可选区间 (下限, 上限)。

    文字版：「杠杆用滑动条选择，范围是零到当前上限」→ 下限恒为 0。
    前端滑条的 min/max 直接取这两个值即可。
    """
    return MIN_LEVERAGE, get_leverage_max(pure_capital)


def validate_leverage(leverage: Any, pure_capital: Any) -> int:
    """校验杠杆是否合法，返回规范化后的 int。

    :raises LeverageExceededError: 超出 0~1000 或超出当前纯资金档位上限
    """
    try:
        value = int(leverage)
    except (TypeError, ValueError) as exc:
        raise LeverageExceededError(
            f"杠杆倍数必须是整数，收到 {leverage!r}",
            leverage=None,
            allowed_max=get_leverage_max(pure_capital),
        ) from exc

    allowed_max = get_leverage_max(pure_capital)

    # 绝对范围校验（0 ~ 1000）
    if value < MIN_LEVERAGE or value > MAX_LEVERAGE:
        raise LeverageExceededError(
            f"杠杆倍数必须在 {MIN_LEVERAGE} ~ {MAX_LEVERAGE} 之间，收到 {value}",
            leverage=value,
            allowed_max=MAX_LEVERAGE,
        )

    # 纯资金档位校验
    if value > allowed_max:
        raise LeverageExceededError(
            f"当前纯资金允许的最高杠杆为 {allowed_max} 倍，收到 {value} 倍",
            leverage=value,
            allowed_max=allowed_max,
        )

    return value


def effective_leverage(leverage: int) -> int:
    """把「0 倍」映射为实际参与保证金计算的有效杠杆（见 ZERO_LEVERAGE_EFFECTIVE）。"""
    return leverage if leverage > 0 else ZERO_LEVERAGE_EFFECTIVE


# ===========================================================================
# 数量与金额计算
# ===========================================================================
def validate_quantity(quantity: Any) -> Decimal:
    """校验并规范化下单数量（文字版 6.4：最小 1 手，大于 1 手允许小数）。

    :return: 量化到 4 位小数的 Decimal
    :raises InvalidQuantityError: 非正、小于 1 手
    """
    qty = to_decimal(quantity)

    # 先按原值判断下限：0.99999 手应当被拒绝，
    # 不能先量化（量化后 0.99999 → 1.0000 会蒙混过关）
    if qty < MIN_QUANTITY:
        raise InvalidQuantityError(
            f"下单数量最小 {MIN_QUANTITY} 手，收到 {qty}（大于 1 手允许小数）"
        )

    qty = money(qty)  # 量化到 4 位小数，与 Numeric(18,4) 对齐
    if qty < MIN_QUANTITY:
        raise InvalidQuantityError(f"下单数量最小 {MIN_QUANTITY} 手，收到 {qty}")

    return qty


def compute_margin(price: Any, quantity: Any, leverage: int) -> Decimal:
    """占用保证金 = 价格 × 数量 ÷ 有效杠杆（设计文档 8.1）。

    ⚠️ leverage=0 时用 effective_leverage() 转成 1，避免除零（见常量注释）。
    """
    price_value = money(price)
    qty = money(quantity)
    return money(price_value * qty / Decimal(effective_leverage(leverage)))


def compute_fee(price: Any, quantity: Any) -> Decimal:
    """手续费 = 价格 × 数量 × 合约乘数(1) × 费率(0.0001)（文字版 6.2）。"""
    price_value = money(price)
    qty = money(quantity)
    return money(price_value * qty * fee_rate())


# ===========================================================================
# 纯资金
# ===========================================================================
async def get_pure_capital(
    session: AsyncSession,
    user: User,
    positions: Optional[Sequence[Position]] = None,
) -> Decimal:
    """纯资金 = 账户余额 − 贷款本金 − 未还利息 − 浮盈（文字版 6.1）。

    :param positions: 已查出的持仓（可选）。传入可避免在一次下单流程里重复查库。
                      注意「浮盈」按**未平仓持仓**的浮动盈亏合计计算。

    注意减号方向：浮盈**越高**纯资金**越低**（盈利被视作不可再放大敞口的收益），
    浮亏则会**抬高**纯资金。这是文字版明确写的口径，照实现。
    """
    if positions is None:
        positions = await fetch_open_positions(session, user.id)

    floating_pnl = total_unrealized_pnl(positions)   # 浮盈为正、浮亏为负
    debt = await get_total_debt(session, user.id)    # 剩余本金 + 未还利息

    return money(user.balance - debt - floating_pnl)


# ===========================================================================
# 下单结果
# ===========================================================================
@dataclass
class OrderResult:
    """一次下单的结果。

    字段说明：
      - trade / position 为 None 表示限价单挂单（尚未成交）
      - required 是下单校验时需要的资金 = margin + fee
      - effective_leverage 是实际参与计算的杠杆（leverage=0 时为 1）
    """

    order: Order
    trade: Optional[Trade]
    position: Optional[Position]
    price: Decimal
    quantity: Decimal
    leverage: int
    effective_leverage: int
    margin: Decimal
    fee: Decimal
    required: Decimal
    is_filled: bool

    def as_dict(self) -> Dict[str, Any]:
        """转成可直接 JSON 序列化的字典（供 API 响应与 WebSocket 广播）。"""
        return {
            "order_id": self.order.id,
            "symbol": self.order.symbol,
            "side": self.order.side.value if isinstance(self.order.side, OrderSide) else str(self.order.side),
            "type": self.order.type.value if isinstance(self.order.type, OrderType) else str(self.order.type),
            "status": self.order.status.value if isinstance(self.order.status, OrderStatus) else str(self.order.status),
            "price": float(self.price),
            "quantity": float(self.quantity),
            "leverage": self.leverage,
            "effective_leverage": self.effective_leverage,
            "margin": float(self.margin),
            "fee": float(self.fee),
            "required": float(self.required),
            "is_filled": self.is_filled,
            "position_id": self.position.id if self.position is not None else None,
            "trade_id": self.trade.id if self.trade is not None else None,
        }


# ===========================================================================
# 下单
# ===========================================================================
def _coerce_side(side: str | OrderSide) -> OrderSide:
    """把 buy/sell 字符串或枚举统一为 OrderSide。"""
    if isinstance(side, OrderSide):
        return side
    try:
        return OrderSide(str(side).strip().lower())
    except ValueError as exc:
        # 方向非法属于参数校验失败，而非数量/价格问题，
        # 故用通用 VALIDATION_ERROR 错误码，前端按 code 分支即可
        raise AppException(
            f"下单方向只能是 buy / sell，收到 {side!r}",
            code=ErrorCode.VALIDATION_ERROR,
            detail={"field": "side", "value": str(side)},
        ) from exc


def _coerce_order_type(order_type: str | OrderType) -> OrderType:
    """把 market/limit 字符串或枚举统一为 OrderType。"""
    if isinstance(order_type, OrderType):
        return order_type
    try:
        return OrderType(str(order_type).strip().lower())
    except ValueError as exc:
        raise AppException(
            f"订单类型只能是 market / limit，收到 {order_type!r}",
            code=ErrorCode.VALIDATION_ERROR,
            detail={"field": "type", "value": str(order_type)},
        ) from exc


def order_side_to_position_side(side: OrderSide) -> PositionSide:
    """订单方向 → 持仓方向（设计文档 8.1 伪代码）。"""
    return PositionSide.LONG if side == OrderSide.BUY else PositionSide.SHORT


async def place_order(
    session: AsyncSession,
    user: User,
    symbol: str,
    side: str | OrderSide,
    quantity: Any,
    leverage: int,
    order_type: str | OrderType = OrderType.MARKET,
    price: Any = None,
    channel_id: Optional[int] = None,
) -> OrderResult:
    """下单：校验 + 撮合（设计文档 8.1）。

    :param session:    异步会话；本函数只 flush，不 commit
    :param user:       下单用户
    :param symbol:     品种代码（CHN/MAT/.../CLS8）
    :param side:       buy / sell
    :param quantity:   数量（手），最小 1，可带小数
    :param leverage:   杠杆倍数，0 ~ 1000，且受纯资金档位限制
    :param order_type: market 市价（立即成交）/ limit 限价（挂单，3 分钟有效）
    :param price:      限价单的委托价（必填且为正）；市价单忽略此参数
    :param channel_id: 所属频道（Mode A 为 None）
    :return: OrderResult

    校验顺序（先便宜后昂贵，先致命后次要）：
        品种 → 账户冻结 → 数量 → 杠杆格式 → 取行情 → 杠杆档位 → 资金
    说明：杠杆的「档位校验」依赖纯资金，而纯资金依赖持仓浮盈，即依赖行情，
          所以窗口价必须放在杠杆校验之前 —— 否则拿不到浮盈就算不出纯资金。

    :raises SymbolNotFoundError:     品种不存在
    :raises PermissionDeniedError:   账户被冻结（断线超 30 秒）
    :raises UserBannedError:         账户被超级导演封禁
    :raises InvalidQuantityError:    数量非法
    :raises LeverageExceededError:   杠杆超限
    :raises InvalidPriceError:       限价单价格非法
    :raises InsufficientMarginError: 保证金（含手续费）不足
    """
    # ---- 1. 品种校验 ----
    if symbol not in SYMBOLS:
        raise SymbolNotFoundError(f"未知品种 {symbol!r}")

    # ---- 2. 账户冻结 / 封禁校验 ----
    # 两个冻结位必须分开判（都是 403，但错误码不同）：
    #   frozen —— 断线超 30 秒（设计文档 11.6），重连即解
    #   banned —— 运营封禁（超级导演手动），需人工解封
    # ⚠️ 不要合并成 `if user.frozen or user.banned` 抛同一个异常，
    #    否则前端无法区分「等一下重连就行」与「你被封号了」。
    if user.frozen:
        raise PermissionDeniedError("账户已被冻结（断线超 30 秒），暂时无法交易")
    if user.banned:
        raise UserBannedError("账号已被封禁，暂时无法交易")

    # ---- 3. 方向 / 类型 / 数量 ----
    order_side = _coerce_side(side)
    order_type_value = _coerce_order_type(order_type)
    qty = validate_quantity(quantity)

    # ---- 4. 取行情（先取一次，全程沿用，避免同一单用到两个价格）----
    current_price = get_current_price(symbol)

    # ---- 5. 纯资金 → 杠杆档位校验 ----
    positions = await fetch_open_positions(session, user.id)
    pure_capital = await get_pure_capital(session, user, positions)
    leverage_value = validate_leverage(leverage, pure_capital)

    # ---- 6. 价格：市价用当前价，限价用委托价 ----
    if order_type_value == OrderType.MARKET:
        # 市价单不滑点，成交价即下单瞬间的当前价（设计文档 6.3：不做滑点）
        exec_price = current_price
    else:
        if price is None:
            raise InvalidPriceError("限价单必须提供委托价 price")
        exec_price = money(price)
        if exec_price <= 0:
            raise InvalidPriceError(f"委托价必须为正，收到 {exec_price}")

    # ---- 7. 保证金与手续费 ----
    margin = compute_margin(exec_price, qty, leverage_value)
    fee = compute_fee(exec_price, qty)
    required = money(margin + fee)

    # ---- 8. 资金校验 ----
    # 设计文档 8.1 伪代码：if user.balance < margin + fee → 保证金不足
    if user.balance < required:
        raise InsufficientMarginError(
            f"保证金不足：需要 {required}（保证金 {margin} + 手续费 {fee}），"
            f"当前余额 {user.balance}",
            required=float(required),
            available=float(user.balance),
        )

    # ---- 9. 创建订单 ----
    is_market = order_type_value == OrderType.MARKET
    order = Order(
        user_id=user.id,
        channel_id=channel_id,
        symbol=symbol,
        side=order_side,
        type=order_type_value,
        # 市价单的 price 列按设计文档 DDL 语义留空（成交价以成交瞬间行情为准），
        # 成交价记录在 trades.price 里；限价单记录委托价
        price=None if is_market else exec_price,
        quantity=qty,
        leverage=leverage_value,
        status=OrderStatus.FILLED if is_market else OrderStatus.PENDING,
        filled_at=now_utc() if is_market else None,
        # 限价单有效期 3 分钟；市价单无过期概念
        expires_at=None if is_market else now_utc() + timedelta(seconds=LIMIT_ORDER_TTL_S),
    )
    session.add(order)
    await session.flush()  # 取到 order.id，供 trade / position 外键使用

    # ---- 10. 限价单：挂单等待，到此结束（不扣款、不建仓）----
    if not is_market:
        # 【已确认（决策 #2）：不冻结资金，只做快照校验】
        #   上面的第 8 步已用「下单那一刻的余额」做过一次快照校验，
        #   确认资金足以覆盖 margin + fee。但 **不预扣、不冻结**：
        #     · users 表没有冻结金额字段，设计文档也未定义冻结规则
        #     · 真正扣款与建仓在成交时执行
        #   成交逻辑见同文件下方的 fill_limit_order()（由 tick 任务的撮合环节调用）。
        return OrderResult(
            order=order,
            trade=None,
            position=None,
            price=exec_price,
            quantity=qty,
            leverage=leverage_value,
            effective_leverage=effective_leverage(leverage_value),
            margin=margin,
            fee=fee,
            required=required,
            is_filled=False,
        )

    # ---- 11. 市价单：立即成交 ----
    trade = Trade(
        order_id=order.id,
        user_id=user.id,
        channel_id=channel_id,
        symbol=symbol,
        side=order_side,
        price=exec_price,
        quantity=qty,
        fee=fee,
    )
    session.add(trade)

    # 扣款：保证金 + 手续费（手续费开仓时收一次）
    user.balance = money(user.balance - required)

    # 建仓：方向 buy→long / sell→short（设计文档 8.1）
    position = Position(
        user_id=user.id,
        channel_id=channel_id,
        symbol=symbol,
        side=order_side_to_position_side(order_side),
        quantity=qty,
        entry_price=exec_price,
        leverage=leverage_value,
        margin=margin,
        status=PositionStatus.OPEN,
        opened_at=now_utc(),
    )
    session.add(position)

    await session.flush()  # 取到 trade.id / position.id

    # ---- 12. 成就判定（杠杆类：小赌怡情 10倍 / 大赌伤身 100倍 / 梭哈 1000倍）----
    # 用**有效杠杆**（0 倍按 1 倍处理，见 ZERO_LEVERAGE_EFFECTIVE）而不是原始入参：
    # 玩家提交 0 倍时实际就是全额保证金（无杠杆），不应因原始值而误判。
    # 成就判定失败绝不影响下单（safe_check_achievements 内部已兜住异常）。
    await safe_check_achievements(
        session,
        user,
        EVENT_LEVERAGE,
        {
            "leverage": effective_leverage(leverage_value),
            "leverage_raw": leverage_value,
            "pnl": Decimal("0"),  # 开仓这一刻还没有浮盈（leverage_win 用不到）
            "symbol": symbol,
            "notional": money(exec_price * qty),
            "position_id": position.id,
        },
    )

    return OrderResult(
        order=order,
        trade=trade,
        position=position,
        price=exec_price,
        quantity=qty,
        leverage=leverage_value,
        effective_leverage=effective_leverage(leverage_value),
        margin=margin,
        fee=fee,
        required=required,
        is_filled=True,
    )


# ===========================================================================
# 限价单成交（供 tick 任务的撮合环节调用）
# ===========================================================================
async def fill_limit_order(
    session: AsyncSession,
    user: User,
    order: Order,
    fill_price: Any = None,
) -> Optional[OrderResult]:
    """对一笔挂单中的限价单尝试成交（设计文档 6.5 + 决策 P4）。

    :param session:    异步会话；只 flush，不 commit
    :param user:       下单用户
    :param order:      待成交的限价单（status 必须为 pending）
    :param fill_price: 成交价；None 表示用**委托价** order.price
                       （本系统不做滑点，达价即按委托价成交）
    :return: 成交则返回 OrderResult；未成交（资金不足）返回 None

    两种结果：
      1) 余额足够 → 生成成交记录 + 建仓 + 扣款，订单置 filled
      2) **余额不足（P4 规则）→ 订单置 cancelled，不成交、不扣款**

    为什么在这甲而不是在 tick 任务里拼：
      保证金/手续费/建仓三个公式必须与 place_order 完全一致，
      写两遍就一定会有一天改歪（且不会报错，只是静默算错钱）。
      因此成交逻辑统一放在本模块，tick 任务只负责“该不该成交”的判断。
    """
    # ---- 1. 只处理仍未完结的限价单 ----
    if order.status != OrderStatus.PENDING:
        return None
    if order.type != OrderType.LIMIT:
        # 市价单无需撮合（下单即成交）；走到这里说明调用方传错了
        raise AppException(
            f"fill_limit_order 仅支持限价单，收到 {order.type}",
            code=ErrorCode.VALIDATION_ERROR,
            detail={"order_id": order.id},
        )

    # ---- 2. 成交价：默认取委托价（不做滑点）----
    if fill_price is None:
        if order.price is None:
            raise InvalidPriceError("限价单缺少委托价，无法成交")
        exec_price = money(order.price)
    else:
        exec_price = money(fill_price)
    if exec_price <= 0:
        raise InvalidPriceError(f"成交价必须为正，收到 {exec_price}")

    # ---- 3. 资金校验（P4：不足则撤单，不成交、不扣款）----
    margin = compute_margin(exec_price, order.quantity, order.leverage)
    fee = compute_fee(exec_price, order.quantity)
    required = money(margin + fee)

    if user.balance < required:
        order.status = OrderStatus.CANCELLED
        order.cancelled_at = now_utc()
        await session.flush()
        return None

    # ---- 4. 成交：写成交记录 ----
    trade = Trade(
        order_id=order.id,
        user_id=user.id,
        channel_id=order.channel_id,
        symbol=order.symbol,
        side=order.side,
        price=exec_price,
        quantity=order.quantity,
        fee=fee,
    )
    session.add(trade)

    # ---- 5. 扣款：保证金 + 手续费（开仓收一次）----
    user.balance = money(user.balance - required)

    # ---- 6. 建仓 ----
    position = Position(
        user_id=user.id,
        channel_id=order.channel_id,
        symbol=order.symbol,
        side=order_side_to_position_side(order.side),
        quantity=order.quantity,
        entry_price=exec_price,
        leverage=order.leverage,
        margin=margin,
        status=PositionStatus.OPEN,
        opened_at=now_utc(),
    )
    session.add(position)

    # ---- 7. 订单置为已成交 ----
    order.status = OrderStatus.FILLED
    order.filled_at = now_utc()

    await session.flush()

    return OrderResult(
        order=order,
        trade=trade,
        position=position,
        price=exec_price,
        quantity=order.quantity,
        leverage=order.leverage,
        effective_leverage=effective_leverage(order.leverage),
        margin=margin,
        fee=fee,
        required=required,
        is_filled=True,
    )

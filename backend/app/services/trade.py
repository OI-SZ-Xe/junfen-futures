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
    LiquidationImminentError,
    StrategyNotFoundError,
    SymbolLockedError,
    SymbolNotFoundError,
    UserBannedError,
)
from app.core.logging import get_logger
from app.models.base import LoanStatus, OrderSide, OrderStatus, OrderType, PositionSide, PositionStatus
from app.models.loan import Loan
from app.models.order import Order
from app.models.position import Position
from app.models.strategy import Strategy
from app.models.trade import Trade
from app.models.user import User
from app.services.achievement import (
    EVENT_LEVERAGE,
    safe_check_achievements,
)
from app.services.engine.base import to_decimal
from app.services.engine.symbols import SYMBOLS
# ★ 行情熔断（单品种波动过大 → 暂停该品种**新开仓**）
#   ⚠️ 与 core.circuit（依赖熔断）完全不同，见 services/market_circuit.py 文件头。
from app.services import market_circuit
from app.services.position import (
    MIN_QUANTITY,
    ZERO_LEVERAGE_EFFECTIVE,
    effective_leverage as _effective_leverage,
    # ★ 按钱包域查持仓（频道资金独立）：下单/预检/撮合都必须只看到“本域”的仓，
    #   否则会用 Mode A 的余额去对频道的仓算杠杆与保证金率。
    fetch_open_positions_in_scope,
    fee_rate,
    get_current_price,
    maintenance_margin,
    maintenance_margin_for_leverage,
    money,
    now_utc,
    projected_margin_ratio,
    risk_snapshot,
    total_margin,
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
    "maintenance_margin_for_leverage",
    "validate_quantity",
    "compute_margin",
    "compute_fee",
    "get_pure_capital",
    "place_order",
    "fill_limit_order",
    "order_side_to_position_side",
]

settings = get_settings()

logger = get_logger(__name__)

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

# 【ZERO_LEVERAGE_EFFECTIVE / effective_leverage 已搬到 services.position】
#   为什么搬：维持保证金率也从本轮开始按杠杆分档，而 0→1 的归一必须与保证金计算共用同一实现；
#   而 trade.py 依赖 position.py（不能反向 import），所以实现放 position.py，
#   这里只是**再导出**，保持所有 `from app.services.trade import effective_leverage` 不变。
#   ⚠️ 不要在这里重新定义一份 —— 两份实现一旦分叉，就会静默地算出不同的保证金/门槛。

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
    """把「0 倍」映射为实际参与保证金计算的有效杠杆（见 ZERO_LEVERAGE_EFFECTIVE）。

    ⚠️ 本名字只是 position.effective_leverage 的**再导出**（真源已搬过去，见常量区注释）：
       用同一对象而不是“再包一层”，是为了让「全项目只有一份实现」可被断言
       （若将来有人在这里重新定义，`trade.effective_leverage is position.effective_leverage`
       就会变 False，测试会当场报错）。
    """
    return _effective_leverage(leverage)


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
    *,
    channel_id: Optional[int] = None,
    balance: Any = None,
) -> Decimal:
    """纯资金 = 账户余额 − 贷款本金 − 未还利息 − 浮盈（文字版 6.1）。

    :param positions: 已查出的持仓（可选）。传入可避免在一次下单流程里重复查库。
                      ⚠️ 必须是与 `channel_id` **同一个域**的持仓（用
                      `position.fetch_open_positions_in_scope`）。
    :param channel_id: None = Mode A；数字 = 该频道。
    :param balance:    钱包余额；None 表示自行按 channel_id 取（需要 session）。

    注意减号方向：浮盈**越高**纯资金**越低**（盈利被视作不可再放大敞口的收益），
    浮亏则会**抬高**纯资金。这是文字版明确写的口径，照实现。

    ★★ 频道域的「总欠款为什么恒为 0」：
      用户拍板的规则 D1 是「频道内**不支持贷款**」—— 借不到，也就不会欠。
      所以频道域的纯资金 = 频道余额 − 浮盈，不需要也不能去减 Mode A 的欠款：
      那个欠款属于大厅那个钱包，拿它去压低频道里的杠杆上限是另一套玩法的事。
      （反过来说，大厅的纯资金也只看大厅的贷款 —— 两边彻底隔离。）
    """
    scope_positions = (
        positions
        if positions is not None
        else await fetch_open_positions_in_scope(
            session,
            user.id,
            channel_id,
            # ★★ Mode A 的纯资金必须只看**手动仓**：策略仓的保证金不是从余额扣的，
            #   它的浮盈也不属于主账户 —— 算进来会让杠杆上限凭空变化。
            #   频道域不存在策略仓（策略只跑 Mode A），传 False 也无影响。
            manual_only=channel_id is None,
        )
    )

    floating_pnl = total_unrealized_pnl(scope_positions)   # 浮盈为正、浮亏为负

    if channel_id is None:
        debt = await get_total_debt(session, user.id)      # 剩余本金 + 未还利息
    else:
        # 见上方说明：频道内没有贷款（D1），所以欠款恒为 0
        debt = Decimal("0")

    cash = await _resolve_balance(session, user, channel_id, balance)
    return money(cash - debt - floating_pnl)


async def _resolve_balance(
    session: AsyncSession,
    user: User,
    channel_id: Optional[int],
    balance: Any = None,
) -> Decimal:
    """取钱包余额（已传入则直接用，否则走 wallet 抽象层）。

    ★ 为什么允许调用方“带余额进来”：
      同一个下单流程里会多次用到余额（校验、预检、快照），
      每次重新查一次 channel_accounts 是多余的（而且在一个流程里
      有被判为不一致的风险）。因此入口处取一次，往下传。
      ⚠️ 但**传进来的必须是 wallet.get_balance 的结果**，
         不要在外面自己写 `if channel_id is None: user.balance else ...` ——
         那就是把「域 → 钱包」的映射复制到调用点，本模块的存在意义就没了。
    """
    if balance is not None:
        return money(balance)
    from app.services.wallet import get_balance  # 延迟导入：wallet 顶层 import 了本模块的 money 使用方

    return await get_balance(session, user, channel_id)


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
    strategy_id: Optional[int] = None,
    from_pool: bool = False,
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
    :param strategy_id: ★ AI 策略 ID（None = 手动单）。仅用于**标记**与反查，
        不决定资金从哪里扣（那是 `from_pool` 的事）。
        两个参数分开是刻意的：将来可能出现“手动帮策略平仓”这类操作，
        那时只需 strategy_id 而不要 from_pool。
    :param from_pool:  ★★ 是否从**策略池**扣保证金与手续费。
        · False（默认）—— 原有行为完全不变（从 users.balance / 频道钱包扣）；
        · True          —— 从 strategies.margin_pool 扣，**┩ users.balance 一行不动**。
        启用时必须同时给 strategy_id，且杠杆被强制为 1 倍（见下方说明）。

    ★★【杠杆为何强制 1 倍】
      策略是“自动跑、无人盯”的，而且每分钟可能反手。若允许它上杠杆，
      一次参数不当（比如 position_pct=100 + 100 倍）就能在一分钟内把池子清零。
      玩家看不到中间过程，只会看到“钱没了”。固定 1 倍把策略的失败方式
      限制在“缓慢亏光”而不是“瞬间爆掉”—— 这两种对玩家的教育意义完全不同。

    ★★【为什么策略单不判成就】
      成就是给**玩家操作**的反馈（“小赌怡情”、“十连跪”）。
      AI 自动下单拿去解成就，等于把玩家的战绩归功于一个滑动条。
      因此 from_pool=True 时**整个成就判定段落跳过**。
      （对应的代价：策略盈利不会计入任何玩家成就 —— 这是刻意的，已报告。）

    :return: OrderResult

    校验顺序（先便宜后昂贵，先致命后次要）：
        品种 → 账号封禁 → 数量 → 杠杆格式 → 取行情 → 杠杆档位 → 资金
    说明：杠杆的「档位校验」依赖纯资金，而纯资金依赖持仓浮盈，即依赖行情，
          所以窗口价必须放在杠杆校验之前 —— 否则拿不到浮盈就算不出纯资金。

    ★【A122】断线冻结（`frozen`）**不再拦住下单** —— 见第 2 步的说明。

    :raises SymbolNotFoundError:     品种不存在
    :raises UserBannedError:         账号被超级导演封禁
    :raises InvalidQuantityError:    数量非法
    :raises LeverageExceededError:   杠杆超限
    :raises InvalidPriceError:       限价单价格非法
    :raises InsufficientMarginError: 保证金（含手续费）不足
    """
    # ---- 1. 品种校验 ----
    if symbol not in SYMBOLS:
        raise SymbolNotFoundError(f"未知品种 {symbol!r}")

    # ---- 2. 封禁校验（⚠️ 断线冻结不再在这里拦）----
    #
    # ★★【A122】为什么把 frozen 从交易门槛里拿掉：
    #   `frozen` 是**会话状态**（「你刚才掉线了」），触发条件极轻：
    #   切标签页、笔记本合盖、WiFi 抽一下 —— 而巡检还要 15 秒才轮到。
    #   玩家什么都没做错，却会在一段时间内**无法下单**（403），
    #   连行情都是刚重连上来的。这与 banned 拆开（A18）是同一个道理：
    #     · frozen = 「你掉线了」→ 只是会话状态，不该损失交易机会
    #     · banned = 「你不许玩了」→ 才该禁止交易
    #   现在 frozen 只影响**推送与界面提示**（见 `ws/manager.thaw_on_connect`）。
    #
    # ⚠️ 保留下来的这条才是真正的门：
    if user.banned:
        raise UserBannedError("账号已被封禁，暂时无法交易")

    # ---- 2.5 行情熔断（只拦**开仓**，不拦平仓）----
    #
    # ★★ 为什么放在这里（很早、很便宜）：
    #   `is_locked` 是**纯内存读**（无 I/O、无 DB），放在其它校验之前可以
    #   让被锁的品种**直接返回**，不做任何取行情/查持仓/算资金的开销。
    #   在 500ms 的 tick 节奏下，这是热路径上最划算的一步。
    #
    # ★★ 为什么 place_order 就是“开仓”这条路径（所以不需要再判断方向）：
    #   本系统是**双向持仓**（order_side_to_position_side：buy→LONG / sell→SHORT），
    #   buy 与 sell 都是**新建**一笔仓位，不存在“sell 一笔把多头平掉”的语义。
    #   平仓走的是另一条路径（api/position 的平仓接口 → services/position.close_*），
    #   那里**完全不检查熔断** —— 这正是需求 Q2「锁定期间必须允许平仓」。
    #
    # ★★ 为什么按 scope（钱包/行情域）查：
    #   频道有**自己一套行情**。频道 3 的插针不该锁住 Mode A 的仓（反之亦然）。
    #   传 None 会让频道玩家被全局熔断误伤、且完全不报错。
    #
    # ★ 为什么连**限价单挂单**也拦：
    #   挂单也是“开仓的意图”；不拦的话玩家可以在一分钟内连挂几十张限价单，
    #   解锁后集中成交 —— 等于绕过了熔断。
    lock_scope = market_circuit.scope_of(channel_id)
    if market_circuit.is_locked(lock_scope, symbol):
        seconds_left = market_circuit.remaining_seconds(lock_scope, symbol)
        raise SymbolLockedError(
            f"{symbol} 因波动过大已暂停交易，剩余 {seconds_left} 秒（平仓不受影响）",
            detail={
                "symbol": symbol,
                "seconds_left": seconds_left,
                "lock_scope": lock_scope,
            },
        )

    # ---- 2.6 资金域：策略池 or 用户钱包（AI 量化策略，2026-10-16）----
    #
    # ★★ 为什么要在这里就确定并锁定资金域，而不是到最后扣款时再分：
    #   下面第 5 步（杠杆档位）与第 8 步（够不够）都是「基于读到的余额做判断」。
    #   若判断用的是 A 钱包、扣款用的是 B 钱包，会出现：
    #     · 用 10 万主账户余额通过了校验，然后去扣一个只有 100 点的策略池；
    #     · 或者反过来：池子明明够，却因为主账户没钱而被拒。
    #   两种都**不会报错**，只是一个看起来“钱凭空多了”/“钱明明够却下不了单”。
    #   因此资金域在**任何余额读之前**就固定下来。
    strategy: Optional[Strategy] = None
    if from_pool:
        if strategy_id is None:
            # 纯编程错误（调用方漏传），早报早好；不用 AppException 是因为它不是业务错误。
            raise ValueError("from_pool=True 时必须提供 strategy_id")
        strategy = await session.get(Strategy, int(strategy_id))
        # 归属校验：不是自己的策略一律当作不存在（不暴露存在性）
        if strategy is None or strategy.user_id != user.id:
            raise StrategyNotFoundError(
                "策略不存在", detail={"strategy_id": strategy_id}
            )
        # 杠杆强制 1 倍（见函数 docstring 的说明）
        leverage = 1

    # ---- 3. 方向 / 类型 / 数量 ----
    order_side = _coerce_side(side)
    order_type_value = _coerce_order_type(order_type)
    qty = validate_quantity(quantity)
    # ---- 4. 取行情（先取一次，全程沿用，避免同一单用到两个价格）----
    current_price = get_current_price(symbol)

    # ---- 5. 纯资金 → 杠杆档位校验 ----
    #    ★★ 必须**按钱包域**取持仓与余额（频道资金独立）：
    #       Mode A 的纯资金只看大厅的仓与大厅的钱；
    #       频道的纯资金只看该频道的仓与频道钱包里的钱。
    #       混用不会报错 —— 只会用别人的钱去算你的杠杆上限。
    #
    # ★★ 【并发 2026-10-14】先锁钱包行，再读余额。
    #   为什么必须锁：下面第 5 步（杠杆档位）与第 8 步（够不够）都是
    #   「基于读到的余额做判断」。两个标签页同时下单时，
    #     两个事务都读到 10 万 → 都算出可用 100 倍 → 都判定钱够 → 都开仓。
    #   最终余额只够一个仓，但**两个仓都已经建好了**（各自都没超档、也没超扣）。
    #   锁住后第二个请求会等到第一个提交，再拿**已扣完**的余额重算。
    #   ⚠️ 锁必须在**任何余额改动之前**（lock_wallet_row 会刷新身份映射）。
    #   ⚠️ 开发/测试用 SQLite，而它**不支持行锁**（SQLAlchemy 静默忽略）——
    #      那种环境里靠的是最后一步 `deduct_balance` 的条件 UPDATE。
    from app.services.wallet import lock_wallet_row  # 延迟导入：与 _resolve_balance 同一理由

    if strategy is not None:
        # ---- 策略单：只看这条策略自己的仓与它自己的池子 ----
        #   ① 必须只取**该策略**的持仓：把玩家手动仓算进来，会用玩家的仓去影响
        #      AI 的手数/爆仓判定（反之亦然）—— 两者本该互不可见；
        #   ② 余额用池子：这是策略能动的唯一一笔钱。
        from app.services.strategy_pool import get_pool_balance, lock_pool_row

        await lock_pool_row(session, strategy)
        positions = await fetch_open_positions_in_scope(
            session, user.id, None, strategy_id=strategy.id
        )
        balance = await get_pool_balance(session, strategy)
        # 杠杆固定 1：不做档位校验（任何纯资金都允许 1 倍，校验只会增加噪音）
        leverage_value = 1
    else:
        await lock_wallet_row(session, user, channel_id)
        # ② 手动单：必须**排除策略仓**。
        #    否则策略仓的保证金（不是从余额扣的）会被算进纯资金，
        #    凭空抬高玩家的杠杆上限 —— 而玩家什么都没做。
        positions = await fetch_open_positions_in_scope(
            session, user.id, channel_id, manual_only=True
        )
        balance = await _resolve_balance(session, user, channel_id)
        pure_capital = await get_pure_capital(
            session, user, positions, channel_id=channel_id, balance=balance
        )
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
    # ★ 频道的钱在 channel_accounts.balance（balance 变量已按域取好，见第 5 步）
    if balance < required:
        raise InsufficientMarginError(
            f"保证金不足：需要 {required}（保证金 {margin} + 手续费 {fee}），"
            f"当前余额 {balance}",
            required=float(required),
            available=float(balance),
        )

    # ---- 8.5 开仓即爆拦截（本轮新增）----
    #
    # ★ 为什么必须单独拦：第 8 步只保证“钱够”，不保证“开完不会立刻爆”。
    #   高杠杆 + 接近满仓时，**开仓手续费本身**就能把钱花到强平线以下：
    #     fee = 保证金 × 杠杆 × 0.01%，而维持保证金门槛 = 保证金 × 0.5%
    #     → 100 倍时 fee ≈ 保证金的 1%，已超过门槛
    #   不拦的后果：下单成功（201）、余额扣对、持仓建对 ——
    #   然后**500ms 后下一个 tick 就被强平**，玩家白交两次手续费。
    #   全程没有任何报错，玩家只会觉得“这游戏莫名其妙吃我钱”。
    #
    # ★ 为什么只拦**市价单**（限价单在成交时再拦）：
    #   限价单挂单时**不扣款**（决策 #2：不预扣、不冻结），
    #   真实资金状态要到成交那一刻才确定 —— 在挂单时校验反而会误伤。
    #   因此限价单的同一校验放在 fill_limit_order() 里（成交前）。
    if order_type_value == OrderType.MARKET:
        _assert_not_instantly_liquidated(
            user=user,
            positions=positions,
            side=order_side,
            quantity=qty,
            price=exec_price,
            leverage=leverage_value,
            margin=margin,
            required=required,
            symbol=symbol,
            channel_id=channel_id,
            # 传本域余额：预检里的“开仓后余额”与“占用比例”都靠它
            balance=balance,
        )

    # ---- 9. 创建订单 ----
    is_market = order_type_value == OrderType.MARKET
    order = Order(
        user_id=user.id,
        channel_id=channel_id,
        symbol=symbol,
        side=order_side,
        type=order_type_value,
        strategy_id=strategy.id if strategy is not None else None,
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
        # 风险快照日志（挂单不扣款，所以四个数与下面前完全一致 —— 但仍有价值：
        # 它能证明“挂单不会改变风险”这个约定确实成立）。
        logger.info(
            "限价挂单 symbol=%s side=%s qty=%s lev=%s 委托价=%s channel=%s | %s",
            symbol,
            order_side.value,
            qty,
            leverage_value,
            exec_price,
            channel_id,
            risk_snapshot(user, positions, balance=balance),
        )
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
        strategy_id=strategy.id if strategy is not None else None,
    )
    session.add(trade)

    # 扣款：保证金 + 手续费（手续费开仓时收一次）
    # ★★ 走 wallet 抽象层（频道资金独立）：
    #   channel_id=None → 扣 users.balance（Mode A 行为与改制前完全一致）；
    #   数字 → 扣 channel_accounts.balance，大厅的钱一行不动。
    #   ⚠️ 用返回值 `balance`，不要再去读 user.balance（频道域下那是大厅的钱）
    #
    # ★★ 【并发 2026-10-14】用 `deduct_balance` 而不是 `add_balance(-required)`：
    #   第 8 步的「余额够不够」是**读出来判的**，从读到扣之间存在窗口；
    #   两个并发请求可以都通过第 8 步，然后都扣 → 余额被扣两次。
    #   `deduct_balance` 把条件写进 UPDATE 的 WHERE（`balance >= required`），
    #   由数据库在行锁内部求值 —— 影响 0 行就意味着“这期间钱被用掉了”。
    #   ★ 这是本流程**真正拦住超扣**的那一步（不依赖行锁，SQLite/PG 都成立）。
    from app.services.wallet import deduct_balance, InsufficientWalletBalanceError

    if strategy is not None:
        # ---- 策略单：从池子扣（原子 + 守卫）----
        #   ★ 这里不再转成 InsufficientMarginError：
        #     两者提示完全不同 ——「主账户保证金不足」该去充值，
        #     「策略池不足」该去给策略入金。而前端按 code 分支。
        from app.services.strategy_pool import InsufficientPoolError, deduct_pool

        try:
            balance = await deduct_pool(session, strategy, required)
        except InsufficientPoolError as exc:
            raise InsufficientMarginError(
                f"策略池余额不足：需要 {required}",
                required=float(required),
                available=float((exc.detail or {}).get("available") or 0),
            ) from exc
    else:
        try:
            balance = await deduct_balance(session, user, required, channel_id=channel_id)
        except InsufficientWalletBalanceError as exc:
            # 到了这里说明：第 8 步校验通过后、扣款前，钱被并发请求用掉了。
            # 对外必须报**同一个** InsufficientMarginError（前端的错误文案/错误码不变），
            # 否则前端会看到一个陌生的错误码而不知怎么处理。
            available_now = (exc.detail or {}).get("available")
            raise InsufficientMarginError(
                f"保证金不足：需要 {required}，当前余额 {available_now}（并发扣款）",
                required=float(required),
                available=float(available_now or 0),
            ) from exc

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
        # ★★★ 锁定本笔的维持保证金率（爆仓线）—— A145 分档改制。
        #
        # 【为什么在建仓时就写进库里】
        #   门槛随杠杆变化，而强平可能发生在**几分钟后**。若强平时按“当时的规则”算，
        #   那么任何一次规则调整都会回头改变已持仓玩家的爆仓线 ——
        #   规则从固定 0.5% 改成按杠杆分档（后来又调过一次值）后，
        #   低杠杆的老仓会被“当场”改写爆仓线 —— 而它可能是几小时前开的。
        #   玩家的风险在开仓那一刻就该定死，所以门槛跟着这一笔锁定。
        #
        # ⚠️ 必须用与预检**同一个函数**（maintenance_margin_for_leverage）：
        #    预检按本笔档位放行、落库却写成别的值的话，就会变成“下单时说安全、下个 tick 被爆”。
        maintenance_margin_rate=maintenance_margin_for_leverage(leverage_value),
        status=PositionStatus.OPEN,
        opened_at=now_utc(),
        # ★ AI 策略仓标识：持仓页靠它把策略仓单独分组（策略仓禁止手动平仓）
        strategy_id=strategy.id if strategy is not None else None,
    )
    session.add(position)

    await session.flush()  # 取到 trade.id / position.id

    # ---- 11.5 风险快照日志（下单后）----
    #
    # ★ 为什么要在“下单后”打而不是下单前：
    #   本轮的 P0（开仓后秒爆）是在**扣完保证金之后**才发生的，
    #   而下单前 balance 还没扣，四个数都“看起来正常”。
    #   押在下单后打，日志里的 balance / equity / total_margin
    #   就是强平判定真正看到的那个状态。
    #
    # ★ 必须把新建的持仓也算进去：
    #   `positions` 是第 5 步查的**开仓前**列表，不含刚建的这一笔。
    #   不补进去的话 total_margin 少一笔，日志里会显示“没持仓却扣了保证金”
    #   —— 那正是最容易把人带偏的那种日志。
    logger.info(
        "下单成交 symbol=%s side=%s qty=%s lev=%s(有效 %s) margin=%s fee=%s channel=%s | %s",
        symbol,
        order_side.value,
        qty,
        leverage_value,
        effective_leverage(leverage_value),
        margin,
        fee,
        channel_id,
        risk_snapshot(user, list(positions) + [position], balance=balance),
    )

    # ---- 12. 成就判定（杠杆类：小赌怡情 10倍 / 大赌伤身 100倍 / 梭哈 1000倍）----
    # 用**有效杠杆**（0 倍按 1 倍处理，见 ZERO_LEVERAGE_EFFECTIVE）而不是原始入参：
    # 玩家提交 0 倍时实际就是全额保证金（无杠杆），不应因原始值而误判。
    # 成就判定失败绝不影响下单（safe_check_achievements 内部已兜住异常）。
    #
    # ★★ 策略单跳过：成就是给**玩家操作**的反馈。AI 自动下单解成就，
    #    等于把玩家的战绩归功于一个滑动条。
    if strategy is None:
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
                # ★ 余额也用**本域**的（频道下单时不该拿大厅余额去判定成就）
                #   Mode A 下 balance == user.balance，与改制前完全一致。
                "balance": balance,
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
# 开仓即爆拦截
# ===========================================================================
def _assert_not_instantly_liquidated(
    *,
    user: User,
    positions: Sequence[Position],
    side: OrderSide,
    quantity: Any,
    price: Any,
    leverage: int,
    margin: Any,
    required: Any,
    symbol: str,
    channel_id: Optional[int],
    balance: Any,
) -> None:
    """拦住「开仓后保证金率就已低于强平线」的单（一开仓必被强平）。

    :param balance: **本域**的可用余额（Mode A = users.balance / 频道 = channel_accounts.balance）。
        ⚠️ 必传。旧实现直接读 `user.balance`，在频道域下会拿大厅的钱
           去算“这笔单会占用多少比例、开完会不会立即爆”—— 结论完全无关，
           而它会直接决定放行还是拦截。

    ★ 为什么这是一笔**必然的亏损**，而不是“玩家自己选的风险”：
      正常的高杠杆是“价格反向波动 X% 才爆”——玩家承担的是市场风险。
      而这里的情况是**开仓那一刻就已经跌破门槛**（手续费自己就超过门槛）：
      下单/建仓/扣款全部成功，500ms 后被强平，玩家白交开+平两次手续费。
      没有任何行情能救它，所以它不是风险，而是**确定的损失**。

    ★ 为什么用该笔自己的杠杆档位做阈值（A145 改制）而不是固定 0.5%：
      门槛现在按**开仓时的杠杆**分档（1~10 倍 0.10% / 11~100 倍 0.25% / 101~1000 倍 0.50%），
      而且日后真正强平时用的也是同一个值 ——
      「预检”与“强平”必须是同一条线，否则会出现“允许下单、下一个 tick 被爆”的缝。

    :raises LiquidationImminentError: 预估保证金率 ≤ 该笔杠杆对应的维持保证金门槛
    """
    # 本单（待开）要用的门槛 —— 就是它将来强平时会用的那一条
    threshold = maintenance_margin_for_leverage(leverage)

    # 构造一个**未入库**的持仓对象：只为复用与真实持仓完全相同的盈亏公式。
    # （tests 里的 make_position() 也是这么做的，不需要 session）
    new_position = Position(
        user_id=user.id,
        channel_id=channel_id,
        symbol=symbol,
        side=order_side_to_position_side(side),
        quantity=money(quantity),
        entry_price=money(price),
        leverage=leverage,
        margin=money(margin),
        # ★ 预检期的持仓也要带上锁定的门槛（与落库时同一个函数），
        #   否则 projected_margin_ratio 的“新仓浮盈”分支拿不到一致口径。
        maintenance_margin_rate=threshold,
        status=PositionStatus.OPEN,
    )

    ratio_after = projected_margin_ratio(
        user=user,
        positions=positions,
        new_position=new_position,
        new_balance=money(balance - money(required)),
    )

    if ratio_after > threshold:
        return

    # ---- 拦截：给出一句能直接照做的提示 ----
    #
    # ★★ 本轮改文案的原因（用户要求）：
    #   旧文案报的是「开仓后保证金率 0.43%（强平线 0.5%）」——
    #   这是**风控口径**，玩家要知道的是“这笔单要花掉我多少钱”。
    #   低杠杆下“保证金率 0.43%”听起来像天书，而“占用 99.5% 的可用资金”一眼就懂。
    #   因此改成以「占用资金比例」为主线，把风控数字降为可选的 detail。
    #
    # 占用比例 = 本单实际花掉的钱 ÷ 下单前可用资金。
    # （花掉的钱 = 保证金 + 手续费，与 place_order 的扣款口径一致；
    #   只看保证金会低估占用，而玩家感受到的正是“钱没了多少”。）
    # ★ 分母用**本域**余额（见上方 balance 参数说明）
    used_ratio = (
        float(money(required) / Decimal(str(balance)))
        if Decimal(str(balance)) > 0
        else None
    )
    used_text = f"{used_ratio * 100:.1f}%" if used_ratio is not None else "几乎全部"

    # 顺手算一个“大概多少手不会立即被强平”，避免玩家只能靠猜。
    # ⚠️ 声明为“估算”：下一格 tick 价格就会变，精确上限应由前端
    #    （带 5% 缓冲的 computeMaxQuantity）或重新尝试来定。
    suggested = _estimate_safe_quantity(
        user=user,
        positions=positions,
        symbol=symbol,
        price=price,
        leverage=leverage,
        threshold=threshold,
        balance=balance,
        channel_id=channel_id,
    )
    if suggested is not None and suggested >= MIN_QUANTITY:
        tail = f"建议手数减至 {suggested} 以内"
    else:
        tail = "请减少数量或降低杠杆"

    raise LiquidationImminentError(
        f"该单会占用 {used_text} 的可用资金，风险极高。{tail}",
        # detail 里同时给风控数字与占用比例：
        #   · margin_ratio_after / maintenance_margin —— 保留（旧前端与旧测试在用）
        #   · used_ratio / leverage —— 本轮新增，供新文案与诊断
        margin_ratio_after=float(ratio_after),
        maintenance_margin=float(threshold),
        max_quantity=float(suggested) if suggested is not None else None,
        used_ratio=used_ratio,
        leverage=effective_leverage(leverage),
        # 带上域信息：多个频道并行时，日志/排查能看出是哪一次请求被拦
        channel_id=channel_id,
    )


def _estimate_safe_quantity(
    *,
    user: User,
    positions: Sequence[Position],
    symbol: str,
    price: Any,
    leverage: int,
    threshold: Any = None,
    balance: Any = None,
    channel_id: Optional[int] = None,
) -> Optional[Decimal]:
    """估算「不会一开仓就被强平」的最大手数（**仅用于报错文案**，不参与任何校验）。

    :param threshold: 本笔杠杆对应的维持保证金门槛；None 则用旧口径 `maintenance_margin()`。
        ★ 必须传入**同一笔单自己的门槛** —— 用固定 0.5% 估出来的手数，
          在低杠杆下会偏离真实安全线（因为低杠杆门槛是 0.10%，与全局 0.5% 差 5 倍），
          于是“建议值本身会被拦” —— 那比不给建议更糟。
    :param balance:   本域可用余额；None 表示 Mode A。频道域必须传频道余额，
        否则估算会拿大厅的钱去算“频道里能开多少手”。
    :param channel_id: 本域频道；None = Mode A。用于复核时的取价（见下）。

    推导（设 q 为手数、eff 为有效杠杆、r 为费率、mm 为维持保证金门槛）：
        开仓后余额 = B − m − f，其中 m = 价×q/eff、f = 价×q×r
        总保证金 = M0 + m，净值 = (B − m − f) + (M0 + m) + P0 = B − f + M0 + P0
        ratio = (净值 − 总保证金) ÷ 总保证金 = (B + P0 − f − m) ÷ (M0 + m)
    令 ratio > mm 解得：
        q < (B + P0 − mm×M0) ÷ [价 × (r + (1+mm)/eff)]
    于是“每手成本”与“可用预算”各只需算一次，无需二分（下单热路径要快）。

    ⚠️ 估算值只保证“按**此刻**价格不会立即爆”，下一格 tick 价格就变了，
       所以文案里写的是“约 … 以内”。精确上限由前端 computeMaxQuantity（带 5% 缓冲）负责。

    ★★ 两个必须注意的实现细节（都是实测踩到的）：
      1) **不能把“每手成本”量化到 4 位小数** —— 它是 0.0823165 这种量级，
         `money()` 会把它变成 0.0823（**变小**）→ 手数被高估。
         实测：量化后建议 1,215,066 手，而那个手数算出来 ratio=0.4797% ——
         **仍然会被强平**（建议值是错的，比没建议更糟）。
      2) **给出建议前必须用真实公式验证一次**：本函数最后用
         `projected_margin_ratio` 复核，不通过就返回 None（宁可不给建议）。
         同时留 **5% 缓冲** —— 与前端「最大」按钮同一约定（避免贴着边界）。
    """
    try:
        eff = effective_leverage(leverage)
        price_value = money(price)
        if price_value <= 0:
            return None

        existing_margin = money(total_margin(positions))
        existing_pnl = money(total_unrealized_pnl(positions))
        # ★ 用**本笔杠杆对应的门槛**（未传时退回旧口径）。
        #   门槛影响两项：每手需要留出的缓冲，以及预算里要扣掉的存量占用。
        threshold = (
            money(threshold) if threshold is not None else maintenance_margin()
        )

        # 每手成本 = 手续费 + 保证金 + 必须留出的维持保证金
        # ⚠️ **不**量化这个值（见上方说明 1）
        per_unit_cost = price_value * (
            fee_rate() + (Decimal(1) + threshold) / Decimal(eff)
        )
        if per_unit_cost <= 0:
            return None

        # 可用预算 = 余额 + 现有浮盈 − 现有持仓已占用的门槛部分
        cash = money(user.balance) if balance is None else money(balance)
        budget = cash + existing_pnl - existing_margin * threshold
        if budget <= 0:
            return None

        # 留 5% 缓冲（与前端「最大」同一约定）
        estimate = budget * Decimal("0.95") / per_unit_cost
        # 向下取到 0.1 手（保守）
        candidate = Decimal(int(estimate * 10)) / Decimal(10)
        if candidate < MIN_QUANTITY:
            return None

        # ---- 用真实公式复核（见上方说明 2）----
        candidate_margin = compute_margin(price_value, candidate, leverage)
        candidate_fee = compute_fee(price_value, candidate)
        check_position = Position(
            user_id=user.id,
            # ★ 必须传**本域**的 channel_id：复核路径会调 unrealized_pnl →
            #   get_current_price(symbol, position.channel_id)。写成固定 None 的话，
            #   频道域下会用 Mode A 的全局价去算频道持仓的浮盈 ——
            #   算出来的“安全手数”与频道里的真实行情无关。
            channel_id=channel_id,
            # ⚠️ 必须传**真实 symbol**：复核路径会调 unrealized_pnl → get_current_price(symbol)，
            #    传空串会抛 SymbolNotFoundError，而它会被本函数的 except 吞掉 ——
            #    表现为“建议值永远是 None”（实测踩过，不会报错，只是静默失效）。
            symbol=symbol,
            side=PositionSide.LONG,
            quantity=candidate,
            entry_price=price_value,
            leverage=leverage,
            margin=candidate_margin,
            # 建议值必须按**同一个门槛**复核，否则会把“建议了一个仍会被拦的手数”当成通过
            maintenance_margin_rate=threshold,
            status=PositionStatus.OPEN,
        )
        check_ratio = projected_margin_ratio(
            user=user,
            positions=positions,
            new_position=check_position,
            new_balance=money(cash - candidate_margin - candidate_fee),
        )
        if check_ratio <= threshold:
            return None  # 验不过就不给建议（宁可不说，也不说错的）
        return candidate
    except Exception:  # noqa: BLE001 - 估算失败不应影响主流程
        return None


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
    # ★ 用**本单所属域**的钱包（order.channel_id）：
    #   限价单的 channel_id 在挂单时就写好了，成交时不能改 ——
    #   否则会出现“在大厅挂的单用频道的钱成交”这种串账。
    #
    # ★★ 【并发 2026-10-14】先锁钱包行：撮合环循环会对**同一个用户的多个挂单**
    #   连续调用本函数，而每一笔都要「读余额 → 判够不够 → 扣」。
    #   不锁的话，两笔挂单可能各自看到同一份余额、各自判定够 ——
    #   于是两笔都成交、余额被扣两次（超扣）。
    from app.services.wallet import deduct_balance, get_balance, lock_wallet_row
    from app.services.wallet import InsufficientWalletBalanceError

    await lock_wallet_row(session, user, order.channel_id)
    balance = await get_balance(session, user, order.channel_id)
    margin = compute_margin(exec_price, order.quantity, order.leverage)
    fee = compute_fee(exec_price, order.quantity)
    required = money(margin + fee)

    if balance < required:
        order.status = OrderStatus.CANCELLED
        order.cancelled_at = now_utc()
        await session.flush()
        return None

    # ---- 3.5 开仓即爆校验（与 place_order 第 8.5 步同一规则） ----
    # ★ 为什么限价单要在这里拦而不是在挂单时：
    #   挂单**不扣款**（决策 #2），真实资金状态要到成交这一刻才确定。
    #   在挂单时校验会误伤（当时钱可能不够，但成交时够了）。
    #
    # ★★ 为什么这里**不能抛异常**（与 place_order 的关键差别）：
    #   本函数由 tick 任务的撮合循环调用（`_match_limit_orders_job`），
    #   若抛异常会**中断整批撮合** —— 一个玩家的一笔坏单会让所有其他人的
    #   限价单这一 tick 全部不成交（且异常被 run_db_task 吞掉，只返回 (0,0,0)，
    #   日志里看不出是“谁把它搞砸了”）。
    #   因此采用与 P4（余额不足）**同型**的处理：不成交、不扣款、置 cancelled。
    #
    # ★ 为什么撤单而不是留在 pending：
    #   它达价了却不能安全开仓，留着只会每 tick 重建一次又失败，直到 3 分钟过期；
    #   而 P4 已经确立了“成交不了就撤”的先例，行为一致才可预测。
    positions = await fetch_open_positions_in_scope(session, user.id, order.channel_id)
    try:
        _assert_not_instantly_liquidated(
            user=user,
            # 限价单在成交前**尚未建仓**，因此现有持仓里不可能包含它，无需排除任何一笔
            positions=positions,
            side=order.side,
            quantity=order.quantity,
            price=exec_price,
            leverage=order.leverage,
            margin=margin,
            required=required,
            symbol=order.symbol,
            channel_id=order.channel_id,
            balance=balance,
        )
    except LiquidationImminentError as exc:
        order.status = OrderStatus.CANCELLED
        order.cancelled_at = now_utc()
        await session.flush()
        logger.warning(
            "限价单因「开仓即爆」被撤: order_id=%s user_id=%s %s %s 手 "
            "（开仓后保证金率 %s，门槛 %s）",
            order.id,
            user.id,
            order.symbol,
            order.quantity,
            exc.detail.get("margin_ratio_after") if exc.detail else None,
            exc.detail.get("maintenance_margin") if exc.detail else None,
        )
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
    # ★ 走钱包抽象层（本单所属域）；用返回值而非 user.balance（频道域下后者是大厅的钱）
    #
    # ★★ 【并发 2026-10-14】条件扣款（与 place_order 同一机制）：
    #   第 3 步的“够不够”是读出来判的；从读到扣之间，另一个并发成交
    #   （两个标签页、或同一人的两张挂单）可能把钱用掉。
    #   条件写进 WHERE 后，影响 0 行 = 钱不够了 → 按 P4 同型处理：撤单、不扣款。
    #   ★ 为什么这里**不能抛异常**：本函数由 tick 撮合循环批量调用，
    #     抛异常会中断整批撮合（P4 的先例也是“撤单”而非“报错”）。
    try:
        await deduct_balance(session, user, required, channel_id=order.channel_id)
    except InsufficientWalletBalanceError:
        order.status = OrderStatus.CANCELLED
        order.cancelled_at = now_utc()
        await session.flush()
        logger.warning(
            "限价单因「并发扣款后余额不足」被撤: order_id=%s user_id=%s 需要 %s",
            order.id,
            user.id,
            required,
        )
        return None

    # ---- 6. 建仓 ----
    # ★ 与 place_order 逐项一致（包括锁定的维持保证金率）——
    #   限价单也是“开仓”，它的门槛必须同样在成交那一刻锁定。
    position = Position(
        user_id=user.id,
        channel_id=order.channel_id,
        symbol=order.symbol,
        side=order_side_to_position_side(order.side),
        quantity=order.quantity,
        entry_price=exec_price,
        leverage=order.leverage,
        margin=margin,
        maintenance_margin_rate=maintenance_margin_for_leverage(order.leverage),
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

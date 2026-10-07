# 文件路径: backend/app/services/position.py
# 用途: 持仓计算 + 平仓，以及交易三件套（trade / position / liquidation）共用的
#       「金额与时间」基础工具、以及价格接口占位。
#
# 设计说明（设计文档 8.2 平仓 / 9.1 持仓计算）
# ------------------------------------------------------------------
# 本模块是「资金数学」的唯一真源，三件套都从这里取公式，避免同一公式在多处各写一遍：
#
#   浮动盈亏   long : pnl = (当前价 − 开仓价) × 数量
#              short: pnl = (开仓价 − 当前价) × 数量
#   账户权益   equity = 余额 + Σ 浮动盈亏
#   保证金率   ratio  = (权益 − Σ 占用保证金) ÷ Σ 占用保证金
#   爆仓条件   ratio ≤ settings.MAINTENANCE_MARGIN（0.5%）
#
# 【关于手续费不计入盈亏】
#   文字版 6.3 明确：「手续费和滑点不计入盈亏，单独显示」。
#   因此 pnl 只由价差产生；手续费 fee 单独一列，从余额里扣。
#   平仓时余额变化 = pnl − fee + 释放的保证金。
#
# 【价格接口占位（重要）】
#   get_current_price() 目前是**占位实现**：
#     1) 若通过 set_current_price() 写过缓存，用缓存值（供 tick 任务与单测注入）
#     2) 否则回退到引擎初始价 get_initial(symbol)
#   后续 market.py 落地后，把本函数实现改为「读 Redis 最新价」即可，
#   三件套的调用方无需任何改动。
#   ⚠️ 因此本文件是「引擎」与「交易」之间的唯一价格接缝，改动只此一处。

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Dict, Iterable, Mapping, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.exceptions import (
    InvalidQuantityError,
    PositionNotFoundError,
    SymbolNotFoundError,
)
from app.models.base import PositionSide, PositionStatus, SettlementReason
from app.models.position import Position
from app.models.settlement import Settlement
from app.models.user import User
from app.services.engine.base import to_decimal
from app.services.engine.symbols import SYMBOLS, get_initial

__all__ = [
    # 基础工具
    "MONEY_QUANT",
    "MIN_QUANTITY",
    "money",
    "fee_rate",
    "maintenance_margin",
    "now_utc",
    # 价格接口（占位）
    "get_current_price",
    "set_current_price",
    "set_current_prices",
    "clear_price_cache",
    # 持仓查询
    "fetch_open_positions",
    "open_only",
    # 持仓计算
    "pnl_for_quantity",
    "unrealized_pnl",
    "total_unrealized_pnl",
    "total_margin",
    "account_equity",
    "margin_ratio",
    "calc_margin_ratio",
    "is_liquidation_triggered",
    # 平仓
    "CloseResult",
    "close_position",
]

settings = get_settings()

# ===========================================================================
# 基础常量
# ===========================================================================
# 金额精度：与数据库 Numeric(18,4) 对齐。所有对外返回的金额都经过它量化，
# 避免出现「引擎里 8 位小数、入库被截断、对账对不上」这类问题。
MONEY_QUANT: Decimal = Decimal("0.0001")

# 最小下单量：1 手（设计文档 6.4 / 用户确认规则：1 手 = 1 币，最小 1 手）。
MIN_QUANTITY: Decimal = Decimal("1")


# ===========================================================================
# 基础工具
# ===========================================================================
def money(value: Any) -> Decimal:
    """把任意数值转成 4 位小数的 Decimal（金额统一入口）。

    用 to_decimal() 做中转：float 会先经 str() 再变 Decimal，
    否则 Decimal(0.1) 会把二进制浮点误差原样带进来。
    """
    return to_decimal(value).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)


def fee_rate() -> Decimal:
    """手续费率（成交金额的 0.01%）。

    settings.FEE_RATE 是 float（0.0001），必须经 str() 转 Decimal，
    直接 Decimal(0.0001) 会得到 0.000100000000000000004792...。
    """
    return Decimal(str(settings.FEE_RATE))


def maintenance_margin() -> Decimal:
    """维持保证金率（爆仓线 0.5%）。"""
    return Decimal(str(settings.MAINTENANCE_MARGIN))


def now_utc() -> datetime:
    """当前时间：**naive UTC**。

    为什么不是 datetime.now(timezone.utc)（带时区）：
    模型层的时间列统一是 DateTime（TIMESTAMP WITHOUT TIME ZONE，见设计文档 DDL），
    PostgreSQL 不会存时区。写入带时区的 datetime 会被 asyncpg 拒绝或隐式丢弃时区，
    因此这里统一产出「去掉 tzinfo 的 UTC 时间」，全系统时间口径一致。
    """
    return datetime.now(timezone.utc).replace(tzinfo=None)


# ===========================================================================
# 价格接口（占位实现，后续由 market.py 接管）
# ===========================================================================
# 进程内价格缓存：键为品种代码，值为 Decimal 最新价。
# tick 任务每秒会写 2 次（500ms 一帧），量很小，dict 足够。
_price_cache: Dict[str, Decimal] = {}


def set_current_price(symbol: str, price: Any) -> Decimal:
    """写入某品种的最新价。

    :raises SymbolNotFoundError: 品种代码不存在
    :raises ValueError:          价格非正
    """
    if symbol not in SYMBOLS:
        raise SymbolNotFoundError(f"未知品种 {symbol!r}")
    value = money(price)
    if value <= 0:
        raise ValueError(f"{symbol} 的最新价必须为正，收到 {value}")
    _price_cache[symbol] = value
    return value


def set_current_prices(prices: Mapping[str, Any]) -> None:
    """批量写入最新价（tick 任务一次更新 11 个品种时用）。"""
    for symbol, price in prices.items():
        if symbol in SYMBOLS:
            value = money(price)
            if value > 0:
                _price_cache[symbol] = value


def clear_price_cache() -> None:
    """清空价格缓存（测试之间隔离、频道重置时使用）。"""
    _price_cache.clear()


def get_current_price(symbol: str) -> Decimal:
    """取某品种的当前价格（**占位实现**，见文件头说明）。

    优先级：
      1) set_current_price() 写过的缓存值
      2) 引擎初始价 get_initial(symbol)

    :raises SymbolNotFoundError: 品种代码不存在
    """
    if symbol not in SYMBOLS:
        raise SymbolNotFoundError(f"未知品种 {symbol!r}")
    cached = _price_cache.get(symbol)
    if cached is not None:
        return cached
    return get_initial(symbol)


def price_overrides() -> Dict[str, Decimal]:
    """返回当前价格缓存的一份拷贝（只读用途，供调试与测试断言）。"""
    return dict(_price_cache)


# ===========================================================================
# 持仓查询
# ===========================================================================
async def fetch_open_positions(session: AsyncSession, user_id: int) -> list[Position]:
    """查询某用户当前**未平仓**的全部持仓。

    只查 status='open'：已平仓的持仓保留在库里（历史记录），
    但绝不参与权益、保证金率、爆仓的计算。
    """
    stmt = select(Position).where(
        Position.user_id == user_id,
        Position.status == PositionStatus.OPEN,
    )
    result = await session.execute(stmt)
    return list(result.scalars().all())


def open_only(positions: Iterable[Position]) -> list[Position]:
    """从给定持仓序列里挑出仍持仓的（内存过滤，用于平仓循环中反复取剩余持仓）。"""
    return [p for p in positions if p.is_open]


# ===========================================================================
# 持仓计算（设计文档 9.1）
# ===========================================================================
def pnl_for_quantity(position: Position, current_price: Any, quantity: Any = None) -> Decimal:
    """计算「指定数量」的浮动盈亏（设计文档 9.1 公式）。

    :param position:     持仓对象
    :param current_price:当前价（由调用方传入，便于整体只用一次行情快照）
    :param quantity:     数量；None 表示用持仓的**全部**数量

    为什么要单独提供 quantity 参数：
    部分平仓时只能按被平掉的那部分算盈亏，不能按全部持仓数量算。
    把公式收在这里，unrealized_pnl（全量）与 close_position（部分）共用同一实现。

    公式：
        做多 pnl = (当前价 − 开仓价) × 数量
        做空 pnl = (开仓价 − 当前价) × 数量
    """
    price = money(current_price)
    qty = position.quantity if quantity is None else to_decimal(quantity)

    if position.side == PositionSide.LONG:
        return money((price - position.entry_price) * qty)
    return money((position.entry_price - price) * qty)


def unrealized_pnl(position: Position, current_price: Any = None) -> Decimal:
    """单个持仓的浮动盈亏（设计文档 9.1）。

    :param current_price: 当前价；None 表示自动取 get_current_price(symbol)
    """
    price = get_current_price(position.symbol) if current_price is None else to_decimal(current_price)
    return pnl_for_quantity(position, price)


def total_unrealized_pnl(positions: Iterable[Position]) -> Decimal:
    """全部**未平仓**持仓的浮动盈亏合计。

    返回总浮盈（可正可负）。注意符号：
    纯资金要把浮盈减掉（见 trade.get_pure_capital），
    所以这里返回的是「浮盈为正、浮亏为负」的自然符号。
    """
    total = Decimal("0")
    for position in open_only(positions):
        total += unrealized_pnl(position)
    return money(total)


def total_margin(positions: Iterable[Position]) -> Decimal:
    """全部未平仓持仓占用的保证金合计。"""
    total = Decimal("0")
    for position in open_only(positions):
        total += position.margin
    return money(total)


def account_equity(user: User, positions: Iterable[Position]) -> Decimal:
    """账户权益 = 余额 + Σ 浮动盈亏（设计文档 9.1）。

    注意与「余额」的区别：余额只在成交时变动，权益随行情实时变动。
    """
    return money(user.balance + total_unrealized_pnl(positions))


def margin_ratio(equity: Any, total_margin_value: Any) -> Decimal:
    """保证金率 = (权益 − 占用保证金) ÷ 占用保证金（设计文档 9.1）。

    :return: 无持仓（占用保证金为 0）时返回 Decimal("Infinity")，
             表示「无穷安全」，与设计文档 9.1 伪代码返回 inf 一致。
             调用方若要做比较，Infinity <= 0.005 恒为 False，行为正确。

    这里刻意拆成「权益」与「保证金」两个纯数值参数，
    不接收 user/positions —— 计算与数据获取分离，便于单测直接验公式。
    """
    equity_value = money(equity)
    margin_value = money(total_margin_value)
    if margin_value <= 0:
        return Decimal("Infinity")
    return (equity_value - margin_value) / margin_value


def calc_margin_ratio(user: User, positions: Iterable[Position]) -> Decimal:
    """便捷版：直接从 user + positions 算保证金率。"""
    position_list = list(positions)
    return margin_ratio(account_equity(user, position_list), total_margin(position_list))


def is_liquidation_triggered(user: User, positions: Iterable[Position]) -> bool:
    """是否应当爆仓：保证金率 ≤ 0.5%（settings.MAINTENANCE_MARGIN）。

    纯判断函数，不产生副作用（不写库、不平仓），
    便于在 tick 任务里高频调用做巡检。
    """
    position_list = list(positions)
    margin_value = total_margin(position_list)
    if margin_value <= 0:
        return False  # 无持仓，不可能爆仓
    return calc_margin_ratio(user, position_list) <= maintenance_margin()


# ===========================================================================
# 平仓（设计文档 8.2）
# ===========================================================================
@dataclass
class CloseResult:
    """一次平仓的结果快照。

    返回 dataclass 而不是 ORM 对象，是为了让调用方拿到**结算那一刻的数值**：
    ORM 对象会在后续 flush/refresh 中继续变化，而结算单要求固化历史。
    """

    position_id: Optional[int]
    symbol: str
    side: str
    quantity: Decimal           # 本次平掉的数量
    close_price: Decimal        # 平仓价
    open_price: Decimal         # 开仓价
    pnl: Decimal                # 已实现盈亏（不含手续费，见文件头说明）
    fee: Decimal                # 平仓手续费
    released_margin: Decimal    # 释放的保证金
    remaining_quantity: Decimal  # 平仓后剩余数量（全平时为 0）
    is_full_close: bool         # 是否一次全平
    reason: str                 # manual / liquidated
    settlement: Settlement      # 落库的结算单

    def as_dict(self) -> Dict[str, Any]:
        """转成可直接 JSON 序列化的字典（供 WebSocket 广播结算单）。"""
        return {
            "position_id": self.position_id,
            "symbol": self.symbol,
            "side": self.side,
            "quantity": float(self.quantity),
            "open_price": float(self.open_price),
            "close_price": float(self.close_price),
            "pnl": float(self.pnl),
            "fee": float(self.fee),
            "released_margin": float(self.released_margin),
            "remaining_quantity": float(self.remaining_quantity),
            "is_full_close": self.is_full_close,
            "reason": self.reason,
        }


async def close_position(
    session: AsyncSession,
    user: User,
    position: Position,
    quantity: Any = None,
    reason: str | SettlementReason = SettlementReason.MANUAL,
) -> CloseResult:
    """平仓（支持全平 / 部分平），设计文档 8.2。

    :param session:  异步会话；本函数只 flush，不 commit（事务边界由调用方掌握）
    :param user:     持仓所属用户（会校验归属，防止串号平仓）
    :param position: 待平仓的持仓
    :param quantity: 平仓数量；None 表示全平
    :param reason:   manual 手动平仓 / liquidated 爆仓或导演强平
    :return: CloseResult

    余额变化 = pnl − fee + 释放保证金（设计文档 8.2 伪代码）。
    ⚠️ 亏损大于保证金时余额会被打成负数，这正是爆仓与「上天台」的触发路径，
       本函数**不做**负余额拦截，交由 liquidation 处理。

    :raises PositionNotFoundError: 持仓不存在 / 已平仓 / 不属于该用户
    :raises InvalidQuantityError:  平仓数量非正或超过持仓数量
    """
    # ---- 1. 校验持仓状态与归属 ----
    if position.user_id != user.id:
        raise PositionNotFoundError("持仓不属于当前用户")
    if not position.is_open:
        raise PositionNotFoundError("持仓已平仓，无法重复平仓")

    # ---- 2. 规范化平仓数量 ----
    qty = position.quantity if quantity is None else to_decimal(quantity)
    qty = money(qty)
    if qty <= 0:
        raise InvalidQuantityError("平仓数量必须为正")
    if qty > position.quantity:
        raise InvalidQuantityError(f"平仓数量 {qty} 超过持仓数量 {position.quantity}")

    # ---- 3. 取平仓价：一次快照，后续全部沿用（避免同一笔平仓用到两个不同价格）----
    close_price = get_current_price(position.symbol)

    # ---- 4. 盈亏与手续费 ----
    # pnl 不含手续费（文字版 6.3：手续费不计入盈亏，单独显示）
    pnl = pnl_for_quantity(position, close_price, qty)
    fee = money(close_price * qty * fee_rate())

    # ---- 5. 释放保证金：按平仓数量占比等比释放 ----
    #     released = 持仓保证金 × (本次平仓数量 ÷ 原持仓数量)
    released_margin = money(position.margin * qty / position.quantity) if position.quantity > 0 else Decimal("0")

    # ---- 6. 结算方向：持仓方向 long/short，而非订单方向 buy/sell ----
    side_value = position.side.value if isinstance(position.side, PositionSide) else str(position.side)
    reason_value = reason.value if isinstance(reason, SettlementReason) else str(reason)

    # ---- 7. 更新余额 ----
    user.balance = money(user.balance + pnl - fee + released_margin)

    # ---- 8. 更新持仓 ----
    is_full_close = qty == position.quantity
    if is_full_close:
        # 全平：置为 closed 并记录时间。
        # ⚠️ 按设计文档 8.2，全平时**不**把 quantity / margin 清零，保留原始规模作为历史。
        #    所有聚合计算（权益、保证金率）都先用 open_only() 过滤 status，
        #    因此保留这两个字段不会影响任何数值。若日后要清零，改这里即可。
        position.status = PositionStatus.CLOSED
        position.closed_at = now_utc()
        remaining_quantity = Decimal("0")
    else:
        # 部分平：数量与保证金同步按比例递减，状态保持 open
        position.quantity = money(position.quantity - qty)
        position.margin = money(position.margin - released_margin)
        remaining_quantity = position.quantity

    # ---- 9. 写入结算单（固化历史快照）----
    settlement = Settlement(
        user_id=user.id,
        position_id=position.id,
        channel_id=position.channel_id,
        symbol=position.symbol,
        side=position.side,
        open_price=position.entry_price,
        close_price=close_price,
        quantity=qty,
        pnl=pnl,
        fee=fee,
        reason=coerce_settlement_reason(reason_value),
        # 显式写入时间：不用 server_default，便于对象创建后立刻可读（测试与广播都需要）
        settled_at=now_utc(),
    )
    session.add(settlement)

    # flush 而非 commit：让 settlement 拿到 id，事务提交交给调用方
    await session.flush()

    return CloseResult(
        position_id=position.id,
        symbol=position.symbol,
        side=side_value,
        quantity=qty,
        close_price=close_price,
        open_price=position.entry_price,
        pnl=pnl,
        fee=fee,
        released_margin=released_margin,
        remaining_quantity=remaining_quantity,
        is_full_close=is_full_close,
        reason=reason_value,
        settlement=settlement,
    )


def coerce_settlement_reason(reason_value: str) -> SettlementReason:
    """把平仓原因字符串转成 SettlementReason 枚举。

    写成独立函数是为了把「外部传字符串」与「ORM 要枚举」这两件事解耦：
    调用方（API 层、定时任务）传 "liquidated" 字符串即可，不必 import 枚举。
    """
    try:
        return SettlementReason(reason_value)
    except ValueError:
        # 未知原因不应让整笔平仓失败，退化为手动平仓并保留语义
        return SettlementReason.MANUAL

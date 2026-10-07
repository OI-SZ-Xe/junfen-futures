# 文件路径: backend/app/schemas/trade.py
# 用途: 成交记录、下单结果、平仓请求与结果模型。
#
# 设计说明
# ------------------------------------------------------------------
# 【为什么不直接把 service 的 dataclass 当响应模型返回】
#   OrderResult / CloseResult 是「服务层内部的结果对象」，字段名与前端约定未必一致
#   （例如前端的 order_id 对应 result.order.id）。若直接把 dataclass 返回，
#   一旦服务层内部重构字段，接口契约就被破坏。
#   因此这里显式定义响应模型，并提供 from_result() 做一次**显式映射**：
#   服务层改内部结构时，只会在这里报错，而不会悄悄改变对外契约。

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any, List, Optional

from pydantic import Field, model_validator

from app.models.base import OrderSide, OrderStatus, OrderType, PositionSide, SettlementReason
from app.schemas.common import Money, OrmModel

__all__ = [
    "TradeOut",
    "OrderResultOut",
    "CloseRequest",
    "CloseResultOut",
    "CloseAllResponse",
    "LiquidationOut",
]


class TradeOut(OrmModel):
    """成交记录（GET /api/trade/trades 列表项）。"""

    id: int
    order_id: int
    user_id: int
    channel_id: Optional[int] = Field(default=None, description="所属频道；Mode A 为 null")
    symbol: str
    side: OrderSide = Field(description="成交方向：buy / sell")
    price: Money = Field(description="成交价")
    quantity: Money = Field(description="成交数量（手）")
    fee: Money = Field(description="手续费（开仓/平仓各收一次）")
    created_at: datetime


class OrderResultOut(OrmModel):
    """下单结果（市价单：已成交；限价单：挂单中）。"""

    order_id: int
    symbol: str
    side: OrderSide
    type: OrderType
    status: OrderStatus
    price: Money = Field(description="成交价（市价）/ 委托价（限价）")
    quantity: Money
    leverage: int = Field(description="请求的杠杆倍数")
    effective_leverage: int = Field(description="实际参与计算的杠杆（0 视作 1）")
    margin: Money = Field(description="占用保证金 = 价格 × 数量 ÷ 有效杠杆")
    fee: Money = Field(description="手续费 = 成交金额 × 0.01%")
    required: Money = Field(description="本次所需资金 = 保证金 + 手续费")
    is_filled: bool = Field(description="是否已成交（限价单挂单时为 false）")
    position_id: Optional[int] = Field(default=None, description="建仓产生的持仓 ID；未成交为 null")
    trade_id: Optional[int] = Field(default=None, description="成交记录 ID；未成交为 null")
    expires_at: Optional[datetime] = Field(default=None, description="限价单过期时间（3 分钟）")
    message: str = Field(default="", description="提示文案")

    @classmethod
    def from_result(cls, result: Any) -> "OrderResultOut":
        """从 services.trade.OrderResult 映射（唯一转换点，见文件头说明）。"""
        order = result.order
        return cls(
            order_id=order.id,
            symbol=order.symbol,
            side=order.side,
            type=order.type,
            status=order.status,
            price=result.price,
            quantity=result.quantity,
            leverage=result.leverage,
            effective_leverage=result.effective_leverage,
            margin=result.margin,
            fee=result.fee,
            required=result.required,
            is_filled=result.is_filled,
            position_id=result.position.id if result.position is not None else None,
            trade_id=result.trade.id if result.trade is not None else None,
            expires_at=order.expires_at,
            message="下单成功，已成交" if result.is_filled else "限价单已挂单，有效期 3 分钟",
        )


class CloseRequest(OrmModel):
    """POST /api/trade/close 请求体（全平 / 部分平共用）。"""

    position_id: int = Field(description="要平仓的持仓 ID")
    quantity: Optional[Decimal] = Field(
        default=None, description="平仓数量；不传表示全平"
    )
    reason: SettlementReason = Field(
        default=SettlementReason.MANUAL,
        description="平仓原因：manual 手动 / liquidated 强制（普通用户只能用 manual）",
    )

    @model_validator(mode="after")
    def _validate(self) -> "CloseRequest":
        if self.quantity is not None and self.quantity <= 0:
            raise ValueError("平仓数量必须为正数；全平请不传 quantity")
        return self


class CloseResultOut(OrmModel):
    """平仓结果。"""

    position_id: Optional[int] = Field(default=None, description="持仓 ID")
    symbol: str
    side: PositionSide = Field(description="持仓方向：long / short（注意不是 buy/sell）")
    quantity: Money = Field(description="本次平掉的数量")
    open_price: Money = Field(description="开仓价")
    close_price: Money = Field(description="平仓价")
    pnl: Money = Field(description="已实现盈亏（不含手续费）")
    fee: Money = Field(description="平仓手续费")
    released_margin: Money = Field(description="释放的保证金")
    remaining_quantity: Money = Field(description="平仓后剩余数量；全平为 0")
    is_full_close: bool = Field(description="是否一次全平")
    reason: SettlementReason = Field(description="manual / liquidated")

    @classmethod
    def from_result(cls, result: Any) -> "CloseResultOut":
        """从 services.position.CloseResult 映射。"""
        return cls(
            position_id=result.position_id,
            symbol=result.symbol,
            side=result.side,
            quantity=result.quantity,
            open_price=result.open_price,
            close_price=result.close_price,
            pnl=result.pnl,
            fee=result.fee,
            released_margin=result.released_margin,
            remaining_quantity=result.remaining_quantity,
            is_full_close=result.is_full_close,
            reason=result.reason,
        )


class CloseAllResponse(OrmModel):
    """一键全平的结果汇总。"""

    closed: List[CloseResultOut] = Field(default_factory=list, description="逐笔平仓明细")
    closed_count: int = Field(description="平掉的持仓笔数")
    total_pnl: Money = Field(description="合计已实现盈亏")
    total_fee: Money = Field(description="合计手续费")
    released_margin: Money = Field(description="合计释放保证金")
    balance_after: Money = Field(description="全平后的账户余额")
    message: str = Field(default="已全部平仓")


class LiquidationOut(OrmModel):
    """爆仓强平结果（供导演手动强平接口与前端弹窗使用）。"""

    triggered: bool = Field(description="是否真的触发了强平")
    margin_ratio_before: Optional[float] = Field(
        default=None, description="强平前保证金率；Infinity 输出 null（无持仓）"
    )
    margin_ratio_after: Optional[float] = Field(default=None, description="强平后保证金率")
    closed: List[CloseResultOut] = Field(default_factory=list, description="被强平的持仓")
    remaining_count: int = Field(description="强平后仍持有的持仓数")
    balance_after: Money = Field(description="强平后余额")
    total_pnl: Money = Field(description="本次强平累计盈亏")
    total_fee: Money = Field(description="本次强平累计手续费")
    is_insolvent: bool = Field(description="强平后是否仍资不抵债（余额为负）")
    action_code: Optional[str] = Field(default=None, description="爆仓后去向：buji / stay / rooftop")
    action_label: Optional[str] = Field(default=None, description="去向按钮文案")

    @classmethod
    def from_result(cls, result: Any) -> "LiquidationOut":
        """从 services.liquidation.LiquidationResult 映射。"""
        action = getattr(result, "action", None)
        return cls(
            triggered=result.triggered,
            margin_ratio_before=_ratio(result.margin_ratio_before),
            margin_ratio_after=_ratio(result.margin_ratio_after),
            closed=[CloseResultOut.from_result(item) for item in result.closed],
            remaining_count=result.remaining_count,
            balance_after=result.balance_after,
            total_pnl=result.total_pnl,
            total_fee=result.total_fee,
            is_insolvent=result.is_insolvent,
            action_code=action.code if action is not None else None,
            action_label=action.label if action is not None else None,
        )


def _ratio(value: Optional[Decimal]) -> Optional[float]:
    """保证金率 → JSON 数字；无穷大 / NaN 输出 null。"""
    if value is None:
        return None
    if value.is_infinite() or value.is_nan():
        return None
    return float(value)

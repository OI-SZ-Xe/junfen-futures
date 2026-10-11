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
    "LeverageTierOut",
    "TradeRulesResponse",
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
    total_fee: Money = Field(description="本次强平累计手续费（**平仓侧**）")
    total_open_fee: Money = Field(
        default=Decimal("0"),
        description=(
            "本次强平持仓的**开仓手续费分摊合计**（A140，推导值）。"
            "开仓费在开仓时已扣，但它也属于“这一把亏掉的钱”："
            "账户真实变化 = −(total_pnl − total_fee − total_open_fee)。"
        ),
    )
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
            total_open_fee=result.total_open_fee,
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


# ===========================================================================
# 交易规则与杠杆档位（GET /api/trade/rules）
# =========================================================================
class LeverageTierOut(OrmModel):
    """一个杠杆档位：纯资金达到 threshold 以上时，最高可用 max_leverage 倍。"""

    threshold: Money = Field(description="该档位的纯资金下限（含）")
    max_leverage: int = Field(description="该档位允许的最高杠杆倍数")


class MaintenanceMarginTierOut(OrmModel):
    """一个维持保证金率（爆仓线）档位（A145 按杠杆分档）。

    ★ 为什么由后端下发而不是前端写死：
      同「杠杆分级」的理由 —— 它是一条会被改的业务规则。
      前端若自己写一张表，后端一调就会出现“界面说 1%，实际按 0.5% 强平”
      这种最难解释的不一致（而且两边都不会报错）。

    ⚠️ `max_leverage = None` 表示“该杠杆及以上”。
    杠杆 0 已被归一到 1 倍，因此 `min_leverage` 从 1 开始。
    """

    min_leverage: int = Field(description="该档位适用杠杆下限（含）")
    max_leverage: Optional[int] = Field(
        default=None, description="该档位适用杠杆上限（含）；null = 该杠杆及以上"
    )
    rate: float = Field(description="维持保证金率，如 0.001 = 0.10%（方案 A：杠杆越低越宽松）")


class TradeRulesResponse(OrmModel):
    """下单面板所需的全部规则参数与账户状态（**前端不自己算分级**）。

    【为什么需要这个接口】
      下单面板要做三件事，都需要「后端才知道」的数字：
        1) 杠杆滑块的上限 —— 由**纯资金**按档位决定
        2) 预估保证金与手续费 —— 需要费率
        3) 展示规则说明（爆仓线、限价有效期、最小手数）
      纯资金 = 余额 − 贷款本金 − 未还利息 − 浮盈，需要跨账户/贷款/持仓三个模块计算。

    【为什么不让前端自己算】
      「按纯资金分级」是一条**有单测覆盖的业务规则**（services/trade.LEVERAGE_TIERS）。
      若前端再实现一遍，两边一旦不一致，就会出现「滑块让选 800 倍，但后端拒绝」
      这种最难解释的现象。因此后端把结果直接算好送过来，前端只负责展示。

    【为什么带 breakdown（balance/debt/floating_pnl）】
      玩家的直觉是「我有 10 万，为什么只能用 100 倍」——因为他没看到贷款和浮盈。
      把算式里的三个量都返回，UI 就能把「纯资金」的来历写清楚，
      而不是让玩家面对一个无法解释的数字。
    """

    # ---- 账户状态（纯资金及其算式）----
    pure_capital: Money = Field(
        description="纯资金 = 余额 − 贷款本金 − 未还利息 − 浮盈；杠杆上限按它分档"
    )
    balance: Money = Field(description="账户余额（纯资金算式的第一项）")
    total_debt: Money = Field(description="总欠款 = 剩余贷款本金 + 未付利息")
    floating_pnl: Money = Field(
        description="未平仓持仓的浮动盈亏合计（正为盈、负为亏）。"
        "注意算式里是**减**浮盈：盈利视作不可再放大敞口的收益"
    )

    # ---- 杠杆 ----
    leverage_min: int = Field(description="杠杆下限（恒为 0；0 表示不加杠杆=全额保证金）")
    leverage_max: int = Field(description="当前纯资金允许的最高杠杆（按档位算出）")
    leverage_tiers: List[LeverageTierOut] = Field(
        default_factory=list,
        description="完整档位表（按纯资金从高到低），前端可据此显示「下一档还差多少」",
    )

    # ---- 其它下单参数（前端预估与说明文案用）----
    fee_rate: float = Field(description="手续费率（成交金额的比例），如 0.0001 = 0.01%")
    maintenance_margin: float = Field(
        description="维持保证金率（爆仓线）—— **高杠杆档（101~1000 倍）**的值，"
        "同时是改制前旧持仓沿用的旧口径。如 0.005 = 0.5%"
    )
    maintenance_margins: List[MaintenanceMarginTierOut] = Field(
        default_factory=list,
        description=(
            "完整的维持保证金率分档表（低 → 高）。"
            "新开的仓按**开仓时的杠杆**取档并锁定在持仓上；"
            "前端展示某杠杆的门槛时应查这张表，不要用 maintenance_margin"
        ),
    )
    min_quantity: Money = Field(description="最小下单手数（1 手 = 1 币）")
    limit_order_ttl_s: int = Field(description="限价单有效期（秒），当前为 180（3 分钟）")
    zero_leverage_effective: int = Field(
        default=1,
        description="杠杆填 0 时实际参与保证金计算的有效杠杆（= 1，即全额保证金）。"
        "前端展示「0x（全额）」时可用它说明",
    )

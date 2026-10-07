# 文件路径: backend/app/schemas/order.py
# 用途: 下单请求与订单响应模型。
#
# 设计说明
# ------------------------------------------------------------------
# 【字段名 type 与内置名冲突】
#   数据库列名与接口字段都叫 type（设计文档 5.2.4 / 8.1），
#   pydantic 允许字段名为 type，仅在本模块内注意不要用到内置 type() 函数。
#
# 【杠杆 0 与上限的关系】
#   schema 只校验「0 ≤ leverage ≤ 1000」这个**格式范围**；
#   「按纯资金分级的实际上限」要读账户资金与浮盈才能算，属于业务规则，
#   由 services/trade.validate_leverage 负责（超限抛 LeverageExceededError → 400）。
#   两处分工明确：schema 拦截明显非法的输入（如 -1、99999），
#   service 拦截依赖账户状态的非法输入（如纯资金 10 万却要 800 倍）。
#
# 【限价单必须带价】
#   在 schema 里就要求 price，让请求在校验阶段（422）被拦下，
#   而不是进到 service 再抛业务异常（400）—— 这是「参数错误」与「业务拒绝」的区别。

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Optional

from pydantic import Field, model_validator

from app.models.base import OrderSide, OrderStatus, OrderType
from app.schemas.common import Money, OptionalMoney, OrmModel

__all__ = [
    "OrderCreate",
    "OrderOut",
    "OrderCancelResponse",
]

# 与 services/trade 保持一致（此处只做格式校验，重复定义是为了避免 schemas 反向依赖 services）
MIN_QUANTITY: Decimal = Decimal("1")
MAX_LEVERAGE: int = 1000
MIN_LEVERAGE: int = 0


class OrderCreate(OrmModel):
    """POST /api/trade/order 请求体（市价单 / 限价单共用）。"""

    symbol: str = Field(max_length=16, description="品种代码，如 MAT / CLS1 / PE")
    side: OrderSide = Field(description="方向：buy 买入 / sell 卖出")
    type: OrderType = Field(default=OrderType.MARKET, description="类型：market 市价 / limit 限价")
    quantity: Decimal = Field(description="数量（手），最小 1，超过 1 可带小数")
    leverage: int = Field(default=0, description="杠杆倍数 0~1000（0 视作 1 倍，全额保证金）")
    price: Optional[Decimal] = Field(default=None, description="限价单的委托价（市价单忽略）")
    channel_id: Optional[int] = Field(default=None, description="所属频道 ID；Mode A 不传")

    @model_validator(mode="after")
    def _validate(self) -> "OrderCreate":
        """数量、杠杆、限价价格三项校验。"""
        # 数量：1 手 = 1 币，最小 1 手（设计文档 6.2）
        if self.quantity < MIN_QUANTITY:
            raise ValueError(f"数量不得小于 {MIN_QUANTITY} 手")

        # 杠杆：格式范围 0~1000（级档限制由 service 判断）
        if not (MIN_LEVERAGE <= self.leverage <= MAX_LEVERAGE):
            raise ValueError(f"杠杆倍数需在 {MIN_LEVERAGE}~{MAX_LEVERAGE} 之间")

        # 限价单：必须有正数委托价
        if self.type == OrderType.LIMIT:
            if self.price is None:
                raise ValueError("限价单必须提供委托价 price")
            if self.price <= 0:
                raise ValueError("委托价必须为正数")
        # 市价单：不允许带价（避免前端误传导致语义混乱，成交价以行情为准）
        if self.type == OrderType.MARKET and self.price is not None:
            raise ValueError("市价单不应提供 price（不做滑点，成交价取当前行情）")

        return self


class OrderOut(OrmModel):
    """订单信息（GET /api/trade/orders 列表项）。"""

    id: int
    user_id: int
    channel_id: Optional[int] = Field(default=None, description="所属频道；Mode A 为 null")
    symbol: str
    side: OrderSide
    type: OrderType
    price: OptionalMoney = Field(default=None, description="委托价；市价单为 null")
    quantity: Money
    leverage: int
    status: OrderStatus = Field(description="pending / filled / cancelled / expired")
    created_at: datetime
    filled_at: Optional[datetime] = None
    cancelled_at: Optional[datetime] = None
    expires_at: Optional[datetime] = Field(default=None, description="限价单过期时间（创建 + 3 分钟）")


class OrderCancelResponse(OrmModel):
    """撤单结果。"""

    order_id: int
    status: OrderStatus
    message: str = Field(default="撤单成功")

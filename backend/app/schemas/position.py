# 文件路径: backend/app/schemas/position.py
# 用途: 持仓响应模型（含实时浮盈、当前价、保证金率贡献）。
#
# 设计说明
# ------------------------------------------------------------------
# 【实时字段从哪来】
#   浮动盈亏、当前价、占用保证金都不是数据库列，而是**计算出来**的。
#   因此在 from_position() 里显式注入当前价（由调用方传入，通常来自
#   services.market.get_current_price），保持 schema 层不直接读 Redis ——
#   这样 schema 仍可被单元测试直接构造，不需要起 Redis。
#
# 【roe（收益率）为什么要判零】
#   roe = 浮盈 ÷ 占用保证金。保证金为 0 只可能出现在脏数据里，
#   直接相除会 ZeroDivisionError 把整个列表接口打成 500，因此显式判零返回 null。

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any, List, Optional

from pydantic import Field

from app.models.base import PositionSide, PositionStatus
from app.schemas.common import Money, OrmModel, Ratio

__all__ = ["PositionOut", "PositionListResponse", "PositionSummary"]


class PositionOut(OrmModel):
    """单个持仓的完整信息。"""

    id: int
    user_id: int
    channel_id: Optional[int] = Field(default=None, description="所属频道；Mode A 为 null")
    symbol: str
    side: PositionSide = Field(description="方向：long 多头 / short 空头")
    quantity: Money = Field(description="持仓数量（部分平仓后递减）")
    entry_price: Money = Field(description="开仓均价")
    leverage: int = Field(description="杠杆倍数")
    margin: Money = Field(description="占用保证金")
    # ★ A145 新增：该笔的维持保证金率（爆仓线）—— 开仓时按杠杆分档**锁定**的值。
    #   为什么要下发给前端：前端现在要给每笔持仓显示/着色自己的门槛。
    #   若前端用全局默认（0.5%）去算，1 倍持仓会被标成“离爆仓很远”（实际门槛是 0.10%）。
    #   None = 改制前的旧持仓，前端应回退到“旧规则 0.5%”（与后端 position_maintenance_margin 同一语义）。
    maintenance_margin_rate: Optional[Decimal] = Field(
        default=None,
        description="开仓时锁定的维持保证金率（爆仓线）；null = 改制前旧持仓，按 0.5%",
    )
    status: PositionStatus = Field(description="open / closed")
    opened_at: datetime
    closed_at: Optional[datetime] = None

    # ---- 实时计算字段（不落库） ----
    current_price: Money = Field(description="该品种当前价")
    unrealized_pnl: Money = Field(description="浮动盈亏（不含手续费）")
    roe: Ratio = Field(default=None, description="浮盈 ÷ 占用保证金；保证金为 0 时为 null")
    notional: Money = Field(description="名义价值 = 当前价 × 数量")

    @classmethod
    def from_position(cls, position: Any, current_price: Decimal) -> "PositionOut":
        """由 ORM 持仓 + 当前价构造（唯一转换点）。"""
        # 复算浮盈：公式与 services.position.pnl_for_quantity 完全一致，
        # 这里直接调模型自带的同名方法，避免两处公式各写一遍
        pnl = position.unrealized_pnl(current_price)
        margin = Decimal(position.margin)
        notional = Decimal(current_price) * Decimal(position.quantity)
        roe: Optional[Decimal] = None
        if margin != 0:
            roe = pnl / margin

        return cls(
            id=position.id,
            user_id=position.user_id,
            channel_id=position.channel_id,
            symbol=position.symbol,
            side=position.side,
            quantity=position.quantity,
            entry_price=position.entry_price,
            leverage=position.leverage,
            margin=position.margin,
            maintenance_margin_rate=position.maintenance_margin_rate,
            status=position.status,
            opened_at=position.opened_at,
            closed_at=position.closed_at,
            current_price=current_price,
            unrealized_pnl=pnl.quantize(Decimal("0.0001")),
            roe=roe,
            notional=notional.quantize(Decimal("0.0001")),
        )


class PositionListResponse(OrmModel):
    """持仓列表 + 账户层面的汇总（前端顶部卡片直接用）。"""

    items: List[PositionOut] = Field(default_factory=list, description="持仓明细")
    count: int = Field(description="持仓笔数")
    total_margin: Money = Field(description="合计占用保证金")
    total_unrealized_pnl: Money = Field(description="合计浮动盈亏")
    balance: Money = Field(description="账户余额（**可用资金**，开仓时已扣掉占用保证金）")
    account_equity: Money = Field(
        description=(
            "账户权益（**净值**）= 余额 + 占用保证金 + 浮动盈亏。"
            "⚠️ 不是「余额 + 浮盈」—— 那会少一个保证金，保证金率会变成负数"
        )
    )
    margin_ratio: Ratio = Field(
        default=None,
        description="保证金率 =（权益 − 占用保证金）÷ 占用保证金；无持仓时为 null",
    )


class PositionSummary(OrmModel):
    """极简持仓信息（供导演控制台等场景使用）。"""

    id: int
    user_id: int
    symbol: str
    side: PositionSide
    quantity: Money
    entry_price: Money
    leverage: int

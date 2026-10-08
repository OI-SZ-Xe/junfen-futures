# 文件路径: backend/app/schemas/settlement.py
# 用途: 结算记录（平仓/强平流水）响应模型。
#
# 设计说明
# ------------------------------------------------------------------
# - side 是**持仓方向** long / short（设计文档 8.2：Settlement(side=position.side)），
#   不是订单的 buy / sell。
# - pnl 不含手续费（文字版 6.3：手续费不计入盈亏，单独显示），
#   因此这里额外给出 net_pnl = pnl − fee，供前端「净收益」列直接使用，
#   免得前端各处自己减、减错方向。
# - 本模型为只读，不含 user_id：结算单接口永远只返回**当前用户**自己的记录，
#   不需要前端再传 user_id（也就杜绝了越权查别人战绩的可能）。

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Optional

from pydantic import Field

from app.models.base import PositionSide, SettlementReason
from app.schemas.common import Money, OptionalMoney, OrmModel

__all__ = ["SettlementOut", "SettlementListResponse"]


class SettlementOut(OrmModel):
    """一条结算记录。"""

    id: int
    position_id: Optional[int] = Field(default=None, description="关联持仓 ID（重置账号后为 null）")
    channel_id: Optional[int] = Field(default=None, description="所属频道；Mode A 为 null")
    symbol: Optional[str] = Field(default=None, description="品种代码")
    side: Optional[PositionSide] = Field(default=None, description="持仓方向：long / short")
    open_price: OptionalMoney = Field(default=None, description="开仓价")
    close_price: OptionalMoney = Field(default=None, description="平仓价")
    quantity: OptionalMoney = Field(default=None, description="平仓数量")
    pnl: OptionalMoney = Field(default=None, description="已实现盈亏（不含手续费）")
    fee: OptionalMoney = Field(default=None, description="平仓手续费")
    net_pnl: OptionalMoney = Field(default=None, description="净盈亏 = pnl − fee")
    reason: Optional[SettlementReason] = Field(default=None, description="manual / liquidated")
    settled_at: datetime = Field(description="结算时间")

    @classmethod
    def from_settlement(cls, settlement: object) -> "SettlementOut":
        """由 ORM 结算单构造，并计算 net_pnl。"""
        out = cls.model_validate(settlement)
        if settlement.pnl is not None:  # type: ignore[attr-defined]
            fee = settlement.fee or Decimal("0")  # type: ignore[attr-defined]
            out.net_pnl = Decimal(settlement.pnl) - Decimal(fee)  # type: ignore[attr-defined]
        return out


class SettlementListResponse(OrmModel):
    """结算记录列表 + 战绩汇总。"""

    items: list[SettlementOut] = Field(default_factory=list, description="结算明细（按时间倒序）")
    count: int = Field(description="本次返回条数")
    total_pnl: Money = Field(description="合计盈亏（不含手续费）")
    total_fee: Money = Field(description="合计手续费")
    win_count: int = Field(description="盈利笔数")
    loss_count: int = Field(description="亏损笔数")
    win_rate: Optional[float] = Field(
        default=None, description="胜率 0~1；无记录时为 null"
    )
    liquidated_count: int = Field(
        default=0,
        description=(
            "强平笔数（reason=liquidated），即生涯爆仓次数。\n\n"
            "★ 为什么放在这里而不是单开一个 /stats 接口：\n"
            "  它本来就是结算单的一个聚合（同一个 WHERE、同一次扫描），\n"
            "  单独开一个接口会让「爆仓次数」与「结算单列表」有了两个真源。\n"
            "★ 与账号重置的关系：结算单在重置时**刻意保留**（成就与战绩统计需要），\n"
            "  因此这个数字是**生涯累计**，不会因为「重新开始」而归零。\n"
            "  前端必须这样标注，否则玩家会以为重置后次数应该清零。"
        ),
    )

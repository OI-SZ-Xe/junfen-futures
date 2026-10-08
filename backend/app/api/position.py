# 文件路径: backend/app/api/position.py
# 用途: 持仓路由 —— 持仓列表、单个持仓详情、结算记录。
#
# 设计说明
# ------------------------------------------------------------------
# 【行情怎么注入】
#   PositionOut 需要「当前价」才能算浮盈。当前价来自 services.market（内存镜像 + Redis），
#   是**同步**读取。因此本文件在构造响应时批量取价（11 个品种一次取完），
#   而不是每个持仓读一次 —— 后者在持仓多时会产生大量重复字典查找。
#
# 【结算记录为什么单独一个子路径】
#   设计文档 16.5 把结算单归在持仓域下（/api/position/settlements），
#   语义上也确实属于「持仓的历史」。因此这里用 /settlements，
#   而不是另开一个 /api/settlement 顶级路由。
#   注意路由顺序：/settlements 必须注册在 /{position_id} **之前**，
#   否则 FastAPI 会把 "settlements" 当成 position_id 去解析（经典的路径匹配坑）。

from __future__ import annotations

import logging
from typing import Annotated, List, Optional

from fastapi import APIRouter, Query
from sqlalchemy import case, func, select

from app.api.deps import CurrentUser, DbSession
from app.core.exceptions import PositionNotFoundError
from app.models.base import PositionStatus, SettlementReason
from app.models.position import Position
from app.models.settlement import Settlement
from app.schemas.position import PositionListResponse, PositionOut
from app.schemas.settlement import SettlementListResponse, SettlementOut
from app.services import market
from app.services.position import (
    account_equity,
    calc_margin_ratio,
    money,
    total_margin,
    total_unrealized_pnl,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/position", tags=["持仓"])

DEFAULT_LIMIT: int = 50
MAX_LIMIT: int = 200


def _price_map() -> dict:
    """一次性取出全部品种的最新价（见文件头说明 1）。"""
    return market.get_all_prices()


# ===========================================================================
# 持仓列表
# ===========================================================================
@router.get(
    "/list",
    response_model=PositionListResponse,
    summary="持仓列表",
    description="返回当前用户的所有未平仓持仓，并附账户汇总（保证金、浮盈、权益、保证金率）。",
)
async def list_positions(
    user: CurrentUser,
    session: DbSession,
    symbol: Annotated[Optional[str], Query(max_length=16, description="按品种过滤")] = None,
    include_closed: Annotated[bool, Query(description="是否包含已平仓的历史持仓")] = False,
) -> PositionListResponse:
    """持仓列表 + 账户汇总。

    汇总字段（合计保证金 / 浮盈 / 权益 / 保证金率）**只统计未平仓持仓**，
    因为已平仓的持仓不再占用保证金、也没有浮动盈亏。
    """
    conditions = [Position.user_id == user.id]
    if not include_closed:
        conditions.append(Position.status == PositionStatus.OPEN)
    if symbol:
        conditions.append(Position.symbol == symbol)

    rows: List[Position] = list(
        (
            await session.execute(
                select(Position).where(*conditions).order_by(Position.id.desc())
            )
        ).scalars().all()
    )

    prices = _price_map()
    items = [
        PositionOut.from_position(position, prices.get(position.symbol, position.entry_price))
        for position in rows
    ]

    # 账户汇总只基于未平仓持仓（见 docstring 说明）
    open_positions = [position for position in rows if position.is_open]
    equity = account_equity(user, open_positions)
    margin_ratio_value = calc_margin_ratio(user, open_positions) if open_positions else None

    return PositionListResponse(
        items=items,
        count=len(items),
        total_margin=total_margin(open_positions),
        total_unrealized_pnl=total_unrealized_pnl(open_positions),
        balance=money(user.balance),
        account_equity=equity,
        margin_ratio=margin_ratio_value,
    )


# ===========================================================================
# 结算记录（必须注册在 /{position_id} 之前，见文件头说明 2）
# ===========================================================================
@router.get(
    "/settlements",
    response_model=SettlementListResponse,
    summary="结算记录",
    description="按时间倒序返回当前用户的结算单（平仓/强平流水），并附战绩汇总。",
)
async def list_settlements(
    user: CurrentUser,
    session: DbSession,
    symbol: Annotated[Optional[str], Query(max_length=16, description="按品种过滤")] = None,
    limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = DEFAULT_LIMIT,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> SettlementListResponse:
    """结算记录列表 + 战绩汇总。

    汇总（合计盈亏 / 手续费 / 胜率）针对**当前用户全部结算单**，
    而不是仅本页 —— 否则前端每翻一页胜率都会变，看起来像 bug。
    """
    conditions = [Settlement.user_id == user.id]
    if symbol:
        conditions.append(Settlement.symbol == symbol)

    rows = (
        await session.execute(
            select(Settlement)
            .where(*conditions)
            .order_by(Settlement.settled_at.desc(), Settlement.id.desc())
            .limit(limit)
            .offset(offset)
        )
    ).scalars().all()

    # 汇总：一次性聚合，避免把全部记录捞进内存
    summary = (
        await session.execute(
            select(
                func.count(Settlement.id),
                func.coalesce(func.sum(Settlement.pnl), 0),
                func.coalesce(func.sum(Settlement.fee), 0),
                # 盈利笔数：pnl > 0
                func.coalesce(func.sum(case((Settlement.pnl > 0, 1), else_=0)), 0),
                # 亏损笔数：pnl < 0
                func.coalesce(func.sum(case((Settlement.pnl < 0, 1), else_=0)), 0),
                # 强平笔数：reason == liquidated（→ 生涯爆仓次数）
                # 用 case 而不是再加一次查询：同一个 WHERE、同一次扫描，
                # 而且保证「爆仓次数」与「结算单列表」永远是同一份数据的两个视角。
                func.coalesce(
                    func.sum(
                        case((Settlement.reason == SettlementReason.LIQUIDATED, 1), else_=0)
                    ),
                    0,
                ),
            ).where(Settlement.user_id == user.id)
        )
    ).one()

    total_count, total_pnl, total_fee, win_count, loss_count, liquidated_count = summary
    decided = int(win_count) + int(loss_count)
    win_rate = (int(win_count) / decided) if decided > 0 else None

    return SettlementListResponse(
        items=[SettlementOut.from_settlement(row) for row in rows],
        count=len(rows),
        total_pnl=money(total_pnl),
        total_fee=money(total_fee),
        win_count=int(win_count),
        loss_count=int(loss_count),
        win_rate=win_rate,
        liquidated_count=int(liquidated_count),
    )


# ===========================================================================
# 单个持仓详情
# ===========================================================================
@router.get(
    "/{position_id}",
    response_model=PositionOut,
    summary="持仓详情",
    description="按 ID 查询单个持仓；只能查自己的持仓（查别人的会返回 404）。",
)
async def get_position(
    position_id: int,
    user: CurrentUser,
    session: DbSession,
) -> PositionOut:
    """单个持仓详情。

    越权防护：查询条件里带上 user_id，别人的持仓直接表现为「不存在」。
    这里刻意返回 404 而不是 403 —— 403 会泄露「该 id 确实存在」的信息。
    """
    position = (
        await session.execute(
            select(Position).where(
                Position.id == position_id,
                Position.user_id == user.id,
            )
        )
    ).scalars().first()

    if position is None:
        raise PositionNotFoundError(f"持仓 {position_id} 不存在或不属于当前用户")

    prices = _price_map()
    return PositionOut.from_position(
        position, prices.get(position.symbol, position.entry_price)
    )

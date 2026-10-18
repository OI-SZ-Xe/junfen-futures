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
#   ★ 必须**按持仓所属频道**取价（本轮 P0 修复）：
#     Mode B/C 的行情是每个频道独立的（导演控自己频道的价）。
#     旧实现调用的是 `market.get_all_prices()`（不传 channel_id）→ 拿到的是
#     **Mode A 的全局价**，于是频道玩家的持仓行会显示 Mode A 的价格与浮盈；
#     而同一次响应里的汇总（total_unrealized_pnl / account_equity）却走了
#     `services.position.unrealized_pnl`（它**传了** channel_id）——
#     于是**同一个响应里两处口径不一致**：明细是全局价、合计是频道价。
#     这类不一致不会报错，只会“看起来不太对”，最难排查。
#     现在两边都用「按频道取价」，与单笔计算完全同源。
#
# 【结算记录为什么单独一个子路径】
#   设计文档 16.5 把结算单归在持仓域下（/api/position/settlements），
#   语义上也确实属于「持仓的历史」。因此这里用 /settlements，
#   而不是另开一个 /api/settlement 顶级路由。
#   注意路由顺序：/settlements 必须注册在 /{position_id} **之前**，
#   否则 FastAPI 会把 "settlements" 当成 position_id 去解析（经典的路径匹配坑）。

from __future__ import annotations

import logging
from decimal import Decimal
from typing import Annotated, Dict, List, Optional, Sequence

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
from app.services.wallet import get_balance

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/position", tags=["持仓"])

DEFAULT_LIMIT: int = 50
MAX_LIMIT: int = 200


def _price_maps(positions: Sequence[Position]) -> Dict[Optional[int], Dict[str, Decimal]]:
    """按「行情域」批量取价（见文件头说明 1）。

    :param positions: 本轮要展示的持仓
    :return: {channel_id: {symbol: price}}；channel_id 为 None 表示 Mode A 全局行情。

    ★ 为什么按域分组，而不是每笔持仓各调一次 get_current_price：
      11 个品种一次取完，同一个域只取一次；
      一个账户在同一域下通常有多笔仓（不同科目/班级），分组可以让
      “取价次数 = 域的个数”而不是“持仓笔数”。

    ★ 为什么 Mode A（None）也要显式入表：
      不传 channel_id 与传 None 在 market 里等价，但显式记录可以让
      “这笔仓用哪张价表”变成一个**查表动作**，而不是调用方每次自己想。
    """
    maps: Dict[Optional[int], Dict[str, Decimal]] = {}
    for position in positions:
        scope = position.channel_id  # None = Mode A；数字 = Mode B/C 频道
        if scope not in maps:
            # get_all_prices 会用初始价补齐缺失品种，因此返回的字典总是完整的
            maps[scope] = market.get_all_prices(scope)
    return maps


def _price_for(
    position: Position,
    price_maps: Dict[Optional[int], Dict[str, Decimal]],
) -> Decimal:
    """取某笔持仓的当前价（按它自己的行情域）。

    ★ 三级回退的顺序与 services.position.get_current_price 完全一致：
      本域价 → 该品种的当前价（内部会回退全局）→ 开仓价兜底。
      开仓价兜底只防脏数据（例如品种被下线），有它就不会因为一笔脏仓
      把整个持仓列表接口打成 500。

    ⚠️ 本函数**不向外抛** SymbolNotFoundError（品种被下线时宁愿显示开仓价，
       也不要用一笔脏仓把整个列表打成 500）；这与 services.market 的严格行为
       不同，是**接口层**刻意做的宽化 —— 读写路径的要求不一样。
    """
    scope = position.channel_id
    prices = price_maps.get(scope)
    price = prices.get(position.symbol) if prices else None
    if price is not None:
        return price
    # 兜底：该域没有这个品种的价（理论上不会发生，get_all_prices 会补齐）
    try:
        return market.get_current_price(position.symbol, scope)
    except Exception:  # noqa: BLE001 —— 脏数据不该让整个列表 500
        logger.warning(
            "持仓取价失败，回退开仓价 position=%s symbol=%s channel=%s",
            position.id,
            position.symbol,
            scope,
        )
        return Decimal(str(position.entry_price))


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
    channel_id: Annotated[
        Optional[int],
        Query(description="钱包域：不传 = Mode A（大厅）；传频道 ID = 只看该频道的仓"),
    ] = None,
) -> PositionListResponse:
    """持仓列表 + 账户汇总。

    汇总字段（合计保证金 / 浮盈 / 权益 / 保证金率）**只统计未平仓持仓**，
    因为已平仓的持仓不再占用保证金、也没有浮动盈亏。

    :param channel_id: ★★ 钱包域（频道资金独立）：
        · 不传（Mode A）→ 只返回 `channel_id IS NULL` 的仓与**大厅余额**；
        · 传频道 ID → 只返回该频道的仓与该**频道钱包余额**。
        旧实现不筛域、且余额固定读 `users.balance`，于是频道页会把
        “大厅的仓 + 大厅的钱”当成“频道账户”展示 —— 每一列都有值，全是错的。
        （若需要跨域总览，那是另一个接口的事，不在本接口默默兼职。）
    """
    conditions = [Position.user_id == user.id]
    # ★ 钱包域筛选（与余额、汇总同域）
    conditions.append(
        Position.channel_id.is_(None) if channel_id is None else Position.channel_id == channel_id
    )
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

    prices = _price_maps(rows)
    items = [
        # ★ 每笔持仓用**它自己那个域**的价（Mode A 全局 / 各频道独立），
        #   与同一响应里的汇总（account_equity / total_unrealized_pnl）同源。
        PositionOut.from_position(position, _price_for(position, prices))
        for position in rows
    ]

    # 账户汇总只基于未平仓持仓（见 docstring 说明）
    open_positions = [position for position in rows if position.is_open]
    # ★★ 汇总必须**排除策略仓**（2026-10-16）：
    #   策略仓的保证金是从 strategies.margin_pool 扣的，**没有从余额扣过**。
    #   把它加进「余额 + Σ保证金 + Σ浮盈」等于凭空多出一笔钱，
    #   而这个虚高的权益会被用来算保证金率 —— 结果是“该爆的不爆”，
    #   而且整份响应里每一个数字都看起来很正常。
    #   列表本身仍然返回全部（前端要分组展示“AI 策略仓”）。
    summary_positions = [p for p in open_positions if p.strategy_id is None]
    # ★★ 余额与权益都用**本域钱包**：
    #   account_equity 默认读 user.balance；不传 balance 的话，
    #   频道页会显示“频道持仓 + 大厅余额”的混合权益（不报错，只是没意义）。
    balance = await get_balance(session, user, channel_id)
    equity = account_equity(user, summary_positions, balance=balance)
    margin_ratio_value = (
        calc_margin_ratio(user, summary_positions, balance=balance) if summary_positions else None
    )

    return PositionListResponse(
        items=items,
        count=len(items),
        total_margin=total_margin(summary_positions),
        total_unrealized_pnl=total_unrealized_pnl(summary_positions),
        balance=balance,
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

    # ★ 单笔详情同样按持仓所属频道取价（与列表、与盈亏公式同一口径）
    price = market.get_current_price(position.symbol, position.channel_id)
    return PositionOut.from_position(position, price)

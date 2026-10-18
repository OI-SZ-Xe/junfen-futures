# 文件路径: backend/app/api/trade.py
# 用途: 交易路由 —— 下单、平仓、一键全平、订单列表、成交列表。
#
# 设计说明
# ------------------------------------------------------------------
# 【所有查询都强制带上 user_id = 当前用户】
#   这是本文件最重要的一条约束：订单、成交、持仓都是玩家私有数据，
#   任何按 id 取单的接口都必须**同时**校验归属，否则改一下 URL 里的 id
#   就能查看/操作别人的持仓（IDOR 越权）。
#   因此 close 接口不是「按 id 直接平仓」，而是「按 id + 当前用户查出持仓，查不到就 404」。
#
# 【事务边界（决策 T5）】
#   服务层只 flush；因此每个写接口在成功返回前显式 await session.commit()。
#
# 【下单为什么不做额外限流】
#   设计文档未定义下单频率限制，故不擅自发明。资金校验（保证金不足即拒绝）
#   本身就是最强的天然节流：账户没钱就下不了单。

from __future__ import annotations

import logging
from typing import Annotated, List, Optional

from fastapi import APIRouter, Query, status
from sqlalchemy import func, select

from app.api.deps import CurrentUser, DbSession
from app.core.exceptions import PositionNotFoundError
from app.models.base import OrderStatus, SettlementReason
from app.models.order import Order
from app.models.position import Position
from app.models.trade import Trade
from app.schemas.common import Paginated, page_meta
from app.schemas.order import OrderCreate, OrderOut
from app.schemas.trade import (
    CloseAllResponse,
    CloseRequest,
    CloseResultOut,
    LeverageTierOut,
    MaintenanceMarginTierOut,
    OrderResultOut,
    TradeOut,
    TradeRulesResponse,
)
from app.services.liquidation import sort_by_loss_desc
from app.services.position import (
    MIN_QUANTITY,
    CloseResult,
    close_position,
    # ★ 按钱包域查持仓（频道资金独立）：不传 channel_id 会拿到全部域的仓
    fetch_open_positions_in_scope,
    fee_rate,
    maintenance_margin,
    maintenance_margin_tier_table,
    money,
    open_only,
    total_unrealized_pnl,
)
from app.services.wallet import get_balance
from app.services.trade import (
    LEVERAGE_TIERS,
    LIMIT_ORDER_TTL_S,
    MIN_LEVERAGE,
    ZERO_LEVERAGE_EFFECTIVE,
    get_leverage_max,
    get_pure_capital,
    get_total_debt,
    place_order,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/trade", tags=["交易"])

# 列表接口的默认与最大条数
DEFAULT_LIMIT: int = 50
MAX_LIMIT: int = 200


# ===========================================================================
# 交易规则 / 杠杆档位
# ===========================================================================
@router.get(
    "/rules",
    response_model=TradeRulesResponse,
    summary="交易规则与当前杠杆上限",
    description=(
        "返回下单面板所需的规则参数，以及**基于当前账户算出的**杠杆上限。\n\n"
        "· 纯资金 = 余额 − 贷款本金 − 未还利息 − 浮盈；杠杆上限按它分档\n"
        "· 档位：纯资金 ≥ 50 万 → 1000 倍；≥ 10 万 → 500 倍；其余 → 100 倍\n"
        "· 同时返回完整档位表，前端可显示「下一档还差多少」\n\n"
        "**为什么前端不自己算**：分级是一条有单测覆盖的业务规则，"
        "前端再实现一遍会导致「滑块让选 800 倍、后端却拒绝」这类无法解释的现象。"
    ),
)
async def get_trade_rules(
    user: CurrentUser,
    session: DbSession,
    channel_id: Annotated[
        Optional[int],
        Query(description="钱包域：不传 = Mode A（大厅）；传频道 ID = 该频道"),
    ] = None,
) -> TradeRulesResponse:
    """交易规则 + 当前账户的杠杆上限。

    只读接口（不写库）：纯资金需要读贷款与持仓，但均为查询。

    :param channel_id: 钱包域（频道资金独立）。
        ★★ **必传才对得上眼前那个界面的钱**：
           在大厅不传（Mode A）；在频道页必须传频道 ID。
           不传而人在频道里时，前端会拿到大厅的纯资金/负债/杠杆上限 ——
           那些数字与频道里能用的钱无关，而且看起来完全正常（不是 0、不是错）。
        ★ 频道域下 `total_debt` 恒为 0（D1：频道内不支持贷款）。
    """
    # 只查一次持仓：get_pure_capital 与浮盈展示共用，避免重复查库
    # ★ 按钱包域查（频道资金独立）
    # ★★ `manual_only=True`：纯资金只能算**手动仓**。策略仓的保证金不在余额里，
    #    把它算进来会让浮盈也参与纯资金 → 玩家的杠杆上限被 AI 的仓左右。
    positions = open_only(
        await fetch_open_positions_in_scope(session, user.id, channel_id, manual_only=True)
    )
    # ★ 余额也按域取（供纯资金与响应体使用）
    balance = await get_balance(session, user, channel_id)

    pure_capital = await get_pure_capital(
        session, user, positions, channel_id=channel_id, balance=balance
    )
    # ★ 频道域没有贷款（D1）→ 欠款恒为 0；只有大厅才算真实的贷款欠款
    debt = await get_total_debt(session, user.id) if channel_id is None else money(0)
    floating = total_unrealized_pnl(positions)

    return TradeRulesResponse(
        pure_capital=pure_capital,
        balance=balance,
        total_debt=debt,
        floating_pnl=floating,
        leverage_min=MIN_LEVERAGE,
        # ★ 真源：与 services.trade.validate_leverage 用**同一个函数**算上限，
        #   因此不可能出现「接口说能用 500 倍、下单却被拒」的不一致。
        leverage_max=get_leverage_max(pure_capital),
        leverage_tiers=[
            # threshold 是 Decimal，经 money()（即 services.position.money）
            # 量化到 4 位小数，再交给 Money 注解序列化成 JSON 数字。
            # 这里直接用 position 的 money —— 与 services.trade 内部用的是**同一个函数**
            # （trade 从 position 导入），不是两套实现。
            LeverageTierOut(threshold=money(threshold), max_leverage=max_leverage)
            for threshold, max_leverage in LEVERAGE_TIERS
        ],
        fee_rate=float(fee_rate()),
        # 高杠杆档 / 旧口径（保留字段：前端旧版本与旧测试都在用）
        maintenance_margin=float(maintenance_margin()),
        # ★ A145：完整分档表（低 → 高）。前端按它算“当前杠杆对应的门槛”，
        #   不得再默认使用 maintenance_margin —— 那会静默地按 0.5% 误判低杠杆。
        maintenance_margins=[
            MaintenanceMarginTierOut(**tier) for tier in maintenance_margin_tier_table()
        ],
        min_quantity=MIN_QUANTITY,
        limit_order_ttl_s=LIMIT_ORDER_TTL_S,
        zero_leverage_effective=ZERO_LEVERAGE_EFFECTIVE,
    )


# ===========================================================================
# 下单
# ===========================================================================
@router.post(
    "/order",
    response_model=OrderResultOut,
    status_code=status.HTTP_201_CREATED,
    summary="下单（市价 / 限价）",
    description=(
        "市价单立即按当前价成交并开仓；限价单挂单等待，有效期 3 分钟。"
        "手续费 0.01%（开平各一次），不做滑点，1 手 = 1 币、最小 1 手。"
        "杠杆 0~1000 倍，实际上限按纯资金分级（0 视作 1 倍，即全额保证金）。"
    ),
)
async def create_order(
    payload: OrderCreate,
    user: CurrentUser,
    session: DbSession,
) -> OrderResultOut:
    """下单。

    全部业务校验（品种、冻结、数量、杠杆档位、资金）都在 services.trade.place_order 内，
    本接口只负责：取当前用户 → 调用服务 → 提交事务 → 转换响应。
    """
    result = await place_order(
        session=session,
        user=user,
        symbol=payload.symbol,
        side=payload.side,
        quantity=payload.quantity,
        leverage=payload.leverage,
        order_type=payload.type,
        price=payload.price,
        channel_id=payload.channel_id,
    )

    # 限价单只挂单、不动钱，但也写了 orders 行，同样需要提交
    await session.commit()

    logger.info(
        "下单 user=%s %s %s qty=%s lev=%s type=%s filled=%s",
        user.id,
        payload.symbol,
        payload.side,
        payload.quantity,
        payload.leverage,
        payload.type,
        result.is_filled,
    )
    return OrderResultOut.from_result(result)


# ===========================================================================
# 平仓
# ===========================================================================
@router.post(
    "/close",
    response_model=CloseResultOut,
    summary="平仓（全平 / 部分平）",
    description="传 quantity 为部分平仓，不传为全平。普通玩家只能手动平仓（reason=manual）。",
)
async def close(
    payload: CloseRequest,
    user: CurrentUser,
    session: DbSession,
) -> CloseResultOut:
    """平掉指定持仓（支持部分平仓）。

    归属校验：查持仓时同时限定 user_id，查不到即 404 ——
    这样即便猜到别人的 position_id 也无法平仓。
    """
    position = (
        await session.execute(
            select(Position).where(
                Position.id == payload.position_id,
                Position.user_id == user.id,  # 防越权：必须属于当前用户
            )
        )
    ).scalars().first()

    if position is None:
        raise PositionNotFoundError(f"持仓 {payload.position_id} 不存在或不属于当前用户")
    if not position.is_open:
        raise PositionNotFoundError("该持仓已平仓，无法重复平仓")

    # 普通玩家不允许伪造 liquidated（爆仓原因只能由系统写入），
    # 否则可以用它污染结算单历史，成就系统的「爆仓」类判定会被玩坏。
    reason = payload.reason
    if reason != SettlementReason.MANUAL:
        logger.info("用户 %s 请求非手动平仓原因 %s，已按 manual 处理", user.id, reason)
        reason = SettlementReason.MANUAL

    result: CloseResult = await close_position(
        session=session,
        user=user,
        position=position,
        quantity=payload.quantity,
        reason=reason,
    )
    await session.commit()
    return CloseResultOut.from_result(result)


# ===========================================================================
# 一键全平
# ===========================================================================
@router.post(
    "/close-all",
    response_model=CloseAllResponse,
    summary="一键全平",
    description="平掉当前账户的全部持仓，返回逐笔明细与汇总。无持仓时返回空列表（不报错）。",
)
async def close_all(
    user: CurrentUser,
    session: DbSession,
    channel_id: Annotated[
        Optional[int],
        Query(description="钱包域：不传 = Mode A（大厅）；传频道 ID = 只平该频道的仓"),
    ] = None,
) -> CloseAllResponse:
    """一键全平。

    无持仓时返回空结果而不是 404：前端「全部平仓」按钮在无持仓时被点击
    属于正常操作，报错反而让前端要额外处理一种分支。

    :param channel_id: ★★ **必须传对**（频道资金独立）：
        · 不传（Mode A）→ 只平 `channel_id IS NULL` 的仓，**不碰频道仓位**；
        · 传频道 ID → 只平该频道的仓，**不碰大厅仓位**。
        旧实现会一次把**所有人所有域**的仓都平掉 —— 那会让“在大厅点全平”
        顺手清掉玩家在某个频道里的仓位（而他可能正在等那个仓位）。
    """
    # ★★ `manual_only=True`：一键全平只能平**手动仓**。
    #   策略仓禁止手动平（需求硬性要求）：玩家一平，AI 会以为自己还有仓
    #   （或相反），下一分钟的信号就全错；而且钱会回主账户而不是池子。
    positions = open_only(
        await fetch_open_positions_in_scope(session, user.id, channel_id, manual_only=True)
    )

    closed: List[CloseResultOut] = []
    total_pnl = money(0)
    total_fee = money(0)
    released = money(0)

    # 按「亏损最大优先」的顺序平，与强平顺序保持一致，
    # 这样同一批持仓无论走手动全平还是爆仓强平，释放资金的顺序都相同
    for position in sort_by_loss_desc(positions):
        if not position.is_open:
            continue
        result = await close_position(session, user, position, reason=SettlementReason.MANUAL)
        closed.append(CloseResultOut.from_result(result))
        total_pnl = money(total_pnl + result.pnl)
        total_fee = money(total_fee + result.fee)
        released = money(released + result.released_margin)

    await session.commit()

    return CloseAllResponse(
        closed=closed,
        closed_count=len(closed),
        total_pnl=total_pnl,
        total_fee=total_fee,
        released_margin=released,
        # 平仓后余额：按域取（上面逐笔平仓已把钱放回对应钱包）
        balance_after=await get_balance(session, user, channel_id),
        message="已全部平仓" if closed else "当前没有持仓",
    )


# ===========================================================================
# 订单列表
# ===========================================================================
@router.get(
    "/orders",
    response_model=Paginated[OrderOut],
    summary="订单列表",
    description="按时间倒序返回当前用户的订单，可按品种与状态过滤。",
)
async def list_orders(
    user: CurrentUser,
    session: DbSession,
    symbol: Annotated[Optional[str], Query(max_length=16, description="按品种过滤")] = None,
    order_status: Annotated[
        Optional[OrderStatus], Query(alias="status", description="按状态过滤")
    ] = None,
    limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = DEFAULT_LIMIT,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> Paginated[OrderOut]:
    """订单列表（只返回自己的订单）。"""
    conditions = [Order.user_id == user.id]
    if symbol:
        conditions.append(Order.symbol == symbol)
    if order_status is not None:
        conditions.append(Order.status == order_status)

    total = int(
        (await session.execute(select(func.count()).select_from(Order).where(*conditions))).scalar() or 0
    )

    rows = (
        await session.execute(
            select(Order)
            .where(*conditions)
            .order_by(Order.id.desc())  # 倒序：最新订单在最前
            .limit(limit)
            .offset(offset)
        )
    ).scalars().all()

    return Paginated[OrderOut](
        items=[OrderOut.model_validate(row) for row in rows],
        meta=page_meta(total, limit, offset),
    )


# ===========================================================================
# 成交列表
# ===========================================================================
@router.get(
    "/trades",
    response_model=Paginated[TradeOut],
    summary="成交列表",
    description="按时间倒序返回当前用户的成交记录，可按品种过滤。",
)
async def list_trades(
    user: CurrentUser,
    session: DbSession,
    symbol: Annotated[Optional[str], Query(max_length=16, description="按品种过滤")] = None,
    limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = DEFAULT_LIMIT,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> Paginated[TradeOut]:
    """成交记录列表（只返回自己的成交）。"""
    conditions = [Trade.user_id == user.id]
    if symbol:
        conditions.append(Trade.symbol == symbol)

    total = int(
        (await session.execute(select(func.count()).select_from(Trade).where(*conditions))).scalar() or 0
    )

    rows = (
        await session.execute(
            select(Trade)
            .where(*conditions)
            .order_by(Trade.id.desc())
            .limit(limit)
            .offset(offset)
        )
    ).scalars().all()

    return Paginated[TradeOut](
        items=[TradeOut.model_validate(row) for row in rows],
        meta=page_meta(total, limit, offset),
    )

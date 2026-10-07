# 文件路径: backend/app/api/leaderboard.py
# 用途: 排行榜路由 —— 资金排行、盈利排行。
#
# 设计说明
# ------------------------------------------------------------------
# 【为什么用「登录可选」的依赖】
#   未登录玩家也能看排行榜（校园大屏/旁观场景），登录后额外标注「我」的名次。
#   因此用 OptionalUser：令牌无效或缺失都不报错，正常返回榜单。
#
# 【导演与匿名玩家不上榜】
#   这是设计文档明确的规则（导演不能上排行榜；匿名玩家不能上排行榜），
#   过滤逻辑在 services/leaderboard.py 里，本文件不重复实现。

from __future__ import annotations

import logging
from typing import Annotated

from fastapi import APIRouter, Query

from app.api.deps import DbSession, OptionalUser
from app.schemas.leaderboard import LeaderboardResponse
from app.services.leaderboard import (
    DEFAULT_LIMIT,
    MAX_LIMIT,
    SCOPE_BALANCE,
    SCOPE_PROFIT,
    get_leaderboard,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/leaderboard", tags=["排行榜"])


@router.get(
    "/balance",
    response_model=LeaderboardResponse,
    summary="资金排行",
    description="按账户余额倒序。仅注册的普通玩家上榜（导演与匿名玩家不上榜）。",
)
async def balance_leaderboard(
    session: DbSession,
    user: OptionalUser,
    limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = DEFAULT_LIMIT,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> LeaderboardResponse:
    """资金排行榜。"""
    return await get_leaderboard(
        session,
        scope=SCOPE_BALANCE,
        limit=limit,
        offset=offset,
        me_id=user.id if user is not None else None,
    )


@router.get(
    "/profit",
    response_model=LeaderboardResponse,
    summary="盈利排行",
    description=(
        "按已实现盈亏合计（Σ 结算单盈亏 − 手续费）倒序。"
        "不含未平仓浮盈与分红等非交易收入（口径见 docs/08 决策记录）。"
    ),
)
async def profit_leaderboard(
    session: DbSession,
    user: OptionalUser,
    limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = DEFAULT_LIMIT,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> LeaderboardResponse:
    """盈利排行榜。"""
    return await get_leaderboard(
        session,
        scope=SCOPE_PROFIT,
        limit=limit,
        offset=offset,
        me_id=user.id if user is not None else None,
    )

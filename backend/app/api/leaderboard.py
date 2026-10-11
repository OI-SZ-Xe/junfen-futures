# 文件路径: backend/app/api/leaderboard.py
# 用途: 排行榜路由 —— 资金排行、盈利排行、**频道榜**。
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
#   ★ 频道榜沿用同一条资格规则（把现有规则沿用到新场景，而不是新发明一条）——
#     可见后果：**匿名玩家在频道里也看不到自己**。若拍摄需要匿名上榜，
#     那是一条新裁定（要开编号）。详见 services/leaderboard.get_channel_leaderboard。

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
    get_channel_leaderboard,
    get_leaderboard,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/leaderboard", tags=["排行榜"])

# ★ 频道榜用**第二个 router**（前缀 /channel），而函数体还在本文件 ——
#   原因：接口路径（/api/channel/{id}/leaderboard）必须落在 /channel 命名空间下，
#   而本文件的职责是“排行榜的算法与接口”，两者不矛盾。
#   ⚠️ 注册在 api/router.py 里紧跟 channel.router 之后（参照那里的注释）。
channel_router = APIRouter(prefix="/channel", tags=["排行榜"])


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


@channel_router.get(
    "/{channel_id}/leaderboard",
    response_model=LeaderboardResponse,
    summary="频道榜（按频道钱包余额）",
    description=(
        "按 **channel_accounts.balance**（频道钱包）倒序，只统计本频道成员。\n\n"
        "★ 与全局 `/api/leaderboard/balance` 的区别：\n"
        "  · 全局榜读 `users.balance`（大厅钱包）；本榜读**频道钱包**；\n"
        "  · 两套钱包完全隔离（D3），因此同一个人在两个榜上的名次本来就可以不同。\n\n"
        "沿用全局榜的上榜资格（导演与匿名玩家不上榜），观察者会上榜。"
    ),
)
async def channel_leaderboard(
    channel_id: int,
    session: DbSession,
    user: OptionalUser,
    limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = DEFAULT_LIMIT,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> LeaderboardResponse:
    """频道榜。

    ★ 用 OptionalUser（登录可选）而不是 CurrentUser：
      与全局榜保持一致 —— 校园大屏/旁观场景需要未登录也能看榜。
      本接口**不校验频道成员身份**（能看到频道榜不意味着能进去交易），
      真正的权限在进入频道页的那些接口上。
    """
    return await get_channel_leaderboard(
        session,
        channel_id=channel_id,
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

# 文件路径: backend/app/api/account.py
# 用途: 账号路由 —— 重置账号（「重新开始」）。
#
# 设计说明
# ------------------------------------------------------------------
# 【为什么这个接口现在才存在】
#   设计文档 9.3 定义了 reset_account，`users.reset_count` 列也早就建好，
#   成就系统里还有「卸载又装」等 reset 类判定 —— 但**没有任何实现**。
#   前端的「上天台 → 重新开始」按钮必须有东西可调，因此在此补齐。
#
# 【为什么只允许「资不抵债」时重置】
#   见 services/account.py 与 core/exceptions.AccountResetNotAllowedError 的长说明：
#   若任何时候都能重置，玩家一亏损就点「重新开始」把亏损抹掉，
#   等于一个无成本的撤销键。门槛与「上天台」的触发条件一致（余额 < 0）。
#   ⚠️ 想改成「随时可重开」，只需把下面 enforce_insolvent 传 False（一处）。
#
# 【事务边界（决策 T5）】
#   服务层只 flush；本接口在成功返回前显式 commit。

from __future__ import annotations

import logging

from fastapi import APIRouter

from app.api.deps import CurrentUser, DbSession
from app.schemas.account import AccountResetResponse, ResetUnlockedAchievement
from app.services.account import reset_account
from app.services.broadcast import notify_player_update

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/account", tags=["账号"])


@router.post(
    "/reset",
    response_model=AccountResetResponse,
    summary="重置账号（重新开始）",
    description=(
        "把账号恢复到初始状态：余额回到初始资金、清除全部未平仓持仓、"
        "取消挂单、结清全部欠款、解除断线冻结，并把重置次数 +1。\n\n"
        "**随时可以重置**，唯一例外是**已被运营封禁（banned）**"
        "（返回 400 `RESET_NOT_ALLOWED`，detail.reason = 'banned'）。\n\n"
        "⚠️ 旧规则曾要求「必须资不抵债才能重置」，已废弃 —— "
        "那会**诱导玩家为了重开而故意爆仓**，与「看清杠杆后果」的教育目的相背。\n\n"
        "清理边界：\n"
        "· 保留：成交记录、结算单、已解锁成就（历史战绩与成就统计需要）\n"
        "· 解冻：frozen（断线冻结是会话状态）\n"
        "· **不解封** banned（否则被封禁的玩家点一下「重新开始」就自己解封了）\n\n"
        "⚠️ 已知缺口：重置只能清空**资金榜**（余额归零名次自然洗牌），"
        "**盈利榜不会变** —— 它的口径是 Σ(结算单盈亏)，而结算单被保留。"
        "要彻底修复需引入「统计基准时刻」，见服务层文件头说明。"
    ),
)
async def reset_my_account(
    user: CurrentUser,
    session: DbSession,
) -> AccountResetResponse:
    """重置当前账号（「重新开始」）。

    「当前账号」由令牌决定，**不接受**任何来自请求体的用户 ID ——
    否则改一下请求体就能重置别人的账号。
    """
    result = await reset_account(session, user)
    await session.commit()

    # 通过 WS 主动推一次玩家状态：前端收到后立即刷新余额与持仓，
    # 不必等它自己下一次轮询（重置后余额从负数跳到 10 万，必须马上体现）。
    await notify_player_update(
        user.id,
        balance=user.balance,
        extra={"reset_count": result.reset_count, "event": "account_reset"},
    )

    logger.info(
        "账号重置完成 user=%s 第 %s 次：余额 %s → %s",
        user.id,
        result.reset_count,
        result.balance_before,
        result.balance_after,
    )

    return AccountResetResponse(
        user_id=result.user_id,
        balance_before=result.balance_before,
        balance_after=result.balance_after,
        reset_count=result.reset_count,
        closed_positions=result.closed_positions,
        cancelled_orders=result.cancelled_orders,
        cleared_loans=result.cleared_loans,
        waived_debt=result.waived_debt,
        unlocked=[
            ResetUnlockedAchievement(**item) for item in result.unlocked
        ],
        message=f"已重新开始（第 {result.reset_count} 次）",
    )

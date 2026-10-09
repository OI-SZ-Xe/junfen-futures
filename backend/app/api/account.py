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
# 【为什么现在可以「随时重置」】
#   见 services/account.py 与 core/exceptions.AccountResetNotAllowedError 的长说明：
#   旧规则要求「必须资不抵债」，但它会**诱导玩家为了重开而故意爆仓** ——
#   而本项目的教育目的正是「看清杠杆的后果」，属于方向性错误。
#   现在的门槛是 `can_reset(user) = not user.banned`（唯一例外：运营封禁）。
#   ⚠️ 历史注释曾写「只允许资不抵债时重置」并在服务层传 enforce_insolvent 参数，
#      该参数已随规则变更删除 —— 不要再把它加回来。
#
# 【事务边界（决策 T5）】
#   服务层只 flush；本接口在成功返回前显式 commit。

from __future__ import annotations

import logging

from fastapi import APIRouter

from app.api.deps import CurrentUser, DbSession
from app.schemas.account import (
    AccountOutcomeResponse,
    AccountResetResponse,
    ResetUnlockedAchievement,
)
from app.services.account import can_reset, reset_account
from app.services.broadcast import notify_player_update
# 本轮结局判定与「爆仓后去向」是同一套规则（设计文档 9.2）。
# 只读、不修改状态；复用它可以避免前端或本文件成为第二个真源。
from app.services.liquidation import evaluate_run_outcome
# money()：把 Decimal 规整到金额精度（全项目统一用它，不要手动 quantize）
from app.services.position import money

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
        "响应里的 `outcome_*` 字段是**重置前**那一轮的结果（buji / stay / rooftop），\n"
        "供前端在重开前展示「你这一轮是怎么结束的」。想先看结局而不想重置，\n"
        "请调 GET /api/account/outcome。\n\n"
        "⚠️ 已知行为：重置只清空**资金榜**与**盈利榜**（后者靠 users.stats_reset_at 划断），\n"
        "而成交记录与结算单**保留**（成就与战绩统计需要）—— 所以「爆仓次数」是生涯累计。"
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
        unlocked=[ResetUnlockedAchievement(**item) for item in result.unlocked],
        outcome_code=result.outcome_code,
        outcome_label=result.outcome_label,
        outcome_assets=result.outcome_assets,
        outcome_debt=result.outcome_debt,
        outcome_insolvent=result.outcome_insolvent,
        message=f"已重新开始（第 {result.reset_count} 次）",
    )


@router.get(
    "/outcome",
    response_model=AccountOutcomeResponse,
    summary="本轮结局预览（只读，不重置）",
    description=(
        "根据当前余额与欠款，判定「这一轮以什么结局结束」：\n\n"
        "· `stay` —— 留在深圳实验（还完欠款还有剩余）\n"
        "· `buji` —— 去布吉中学（归零或正好还完）\n"
        "· `rooftop` —— 上天台（资不抵债，即**穿仓**）\n\n"
        "⚠️ **本接口不修改任何状态**，可安全反复调用。\n"
        "它服务于「重新开始前先给玩家看一眼本轮结局」——\n"
        "让玩家确认后再真正重置，而不是立刻把数据抹掉。"
    ),
)
async def get_my_outcome(
    user: CurrentUser,
    session: DbSession,
) -> AccountOutcomeResponse:
    """查看当前这一轮的结局（只读）。

    ★ 为什么要做成接口而不是让前端自己算：
      判定树涉及「余额」「贷款本金 + 利息」以及「还完之后是否正好归零」三件事，
      而且规则的真源在 services/liquidation.py。
      前端重算会成为第二个真源：后端一改门槛就会出现
      「弹窗说去布吉、实际是上天台」这类**不报错**的不一致。
    """
    outcome = await evaluate_run_outcome(session, user)
    balance = money(user.balance)

    return AccountOutcomeResponse(
        code=outcome.code,
        label=outcome.label,
        total_assets=outcome.total_assets,
        total_debt=outcome.total_debt,
        is_insolvent=outcome.is_insolvent,
        balance=balance,
        # 还清欠款后的净额；负数 = 还不清 → 对应 rooftop 的判定
        net_after_repay=money(balance - outcome.total_debt),
        # ⚠️ 与重置接口用同一个门槛函数，避免两处各判一次将来改规则漏改
        can_reset=can_reset(user),
    )

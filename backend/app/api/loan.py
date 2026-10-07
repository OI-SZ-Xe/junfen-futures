# 文件路径: backend/app/api/loan.py
# 用途: 贷款路由 —— 借款、还款、贷款状态。
#
# 设计说明
# ------------------------------------------------------------------
# 【本层只做三件事】
#   1) 参数与权限（FastAPI / pydantic 已保证）
#   2) 事务边界：**由本层 commit**（服务层只 flush，规则 T5）
#   3) ORM → 响应模型（Pydantic schema）
#   所有业务规则（上限 200000、同时只能一笔、先还本金、大额 1 小时期限……）
#   全部在 services/loan.py 里，本层**不得**再判断一次 ——
#   否则就会像设计文档里那样出现两份口径（参见决策 T5 的教训）。
#
# 【为什么 commit 在 API 层】
#   借款/还款都是「多步写」（改余额 + 写贷款 + 写审计 + 解锁成就），
#   服务层只 flush，由本层在全部步骤成功后一次性提交；
#   任何一步抛异常，FastAPI 的依赖（get_db）会 rollback，不会留下半成品。
#
# 【成就解锁的返回】
#   借款/还款返回体里带上本次新解锁的成就（unlocked 字段），
#   前端可以直接弹成就 toast，不必依赖 WebSocket 推送到达的时序。

from __future__ import annotations

import logging
from typing import List

from fastapi import APIRouter, Request, status
from pydantic import Field

from app.api.deps import CurrentUser, DbSession, get_client_ip
from app.core.config import get_settings
from app.schemas.common import OrmModel
from app.schemas.loan import (
    LoanBorrowRequest,
    LoanOut,
    LoanRepayRequest,
    LoanRepayResponse,
    LoanStatusResponse,
)
from app.services import loan as loan_service
from app.services.position import money

logger = logging.getLogger(__name__)
settings = get_settings()

router = APIRouter(prefix="/loan", tags=["贷款"])


# ===========================================================================
# 响应模型：在 schema 基础上补「本次解锁的成就」
# ===========================================================================
class UnlockedOut(OrmModel):
    """一条新解锁的成就（前端可直接弹 toast）。"""

    code: str
    name: str
    description: str = Field(default="")


class LoanBorrowResponse(LoanOut):
    """借款响应：贷款信息 + 本次解锁的成就。"""

    unlocked: List[UnlockedOut] = Field(
        default_factory=list, description="本次借款新解锁的成就"
    )


class LoanRepayOut(LoanRepayResponse):
    """还款响应：在标准还款结果上补解锁成就。"""

    unlocked: List[UnlockedOut] = Field(
        default_factory=list, description="本次还款新解锁的成就"
    )


# ===========================================================================
# 转换工具
# ===========================================================================
def _to_loan_out(loan) -> LoanOut:  # noqa: ANN001 - Loan ORM
    """ORM → 响应模型（补上 total_debt 这个计算字段）。"""
    out = LoanOut.model_validate(loan)
    out.total_debt = money(loan.remaining + loan.interest)
    return out


def _to_unlocked(items) -> List[UnlockedOut]:  # noqa: ANN001
    return [
        UnlockedOut(code=item.code, name=item.name, description=item.description or "")
        for item in items
    ]


# ===========================================================================
# 贷款状态
# ===========================================================================
@router.get(
    "/status",
    response_model=LoanStatusResponse,
    summary="贷款状态",
    description=(
        "返回当前贷款、按当前时间重算的应付利息、总欠款、是否逾期与剩余期限，"
        "并附带全部规则参数（上限、利率、计息周期、大额阈值与期限）供前端展示。"
    ),
)
async def loan_status(
    user: CurrentUser,
    session: DbSession,
) -> LoanStatusResponse:
    """查询贷款状态（纯读取）。

    利息口径与定时任务、与还款时的实际扣款完全一致（都走 services.loan.calculate_interest），
    因此前端展示的数字不会与到期实际扣款出现偏差。
    """
    info = await loan_service.get_loan_status(session, user)

    max_amount = money(settings.LOAN_MAX)
    due_threshold = money(settings.LOAN_DUE_THRESHOLD)

    return LoanStatusResponse(
        has_loan=info.has_loan,
        loan=_to_loan_out(info.loan) if info.loan is not None else None,
        accrued_interest=money(info.accrued_interest),
        total_debt=money(info.total_debt),
        due_at=info.due_at,
        is_overdue=info.is_overdue,
        seconds_left=info.seconds_left,
        max_amount=max_amount,
        interest_rate=settings.LOAN_INTEREST_RATE,
        interest_interval_s=settings.LOAN_INTEREST_INTERVAL_S,
        due_threshold=due_threshold,
        due_seconds=settings.LOAN_DUE_SECONDS,
    )


# ===========================================================================
# 借款
# ===========================================================================
@router.post(
    "/borrow",
    response_model=LoanBorrowResponse,
    status_code=status.HTTP_201_CREATED,
    summary="借款",
    description=(
        "借款并入账。规则：最高 200000；同一时刻最多一笔未结清贷款；"
        "超过 100000 的大额借款必须在 1 小时内还清，否则会被强制平仓。"
    ),
)
async def borrow(
    payload: LoanBorrowRequest,
    user: CurrentUser,
    session: DbSession,
    request: Request,
) -> LoanBorrowResponse:
    """借款。

    :raises LoanLimitExceededError:  金额超过 settings.LOAN_MAX
    :raises LoanAlreadyActiveError:  已有未结清贷款
    :raises AppException:            金额非法（非正数）

    服务层只 flush；这里在成功后才 commit，保证「余额到账 + 贷款入库 + 审计 + 成就」
    要么全成、要么全不成。
    """
    result = await loan_service.borrow(
        session,
        user,
        payload.amount,
        ip=get_client_ip(request),
    )
    await session.commit()

    out = LoanBorrowResponse.model_validate(result.loan)
    out.total_debt = money(result.loan.remaining + result.loan.interest)
    out.unlocked = _to_unlocked(result.unlocked)
    return out


# ===========================================================================
# 还款
# ===========================================================================
@router.post(
    "/repay",
    response_model=LoanRepayOut,
    summary="还款",
    description=(
        "还款。规则：**先还本金，剩余还利息**；本金还完即结清（利息冻结，不再增长）；"
        "还款金额不得超过应还总额。"
    ),
)
async def repay(
    payload: LoanRepayRequest,
    user: CurrentUser,
    session: DbSession,
    request: Request,
) -> LoanRepayOut:
    """还款。

    :raises LoanNotFoundError:        当前没有未结清贷款
    :raises LoanRepayExceededError:   还款金额超过应还总额
    :raises InsufficientBalanceError: 余额不足
    :raises AppException:             金额非法（非正数）
    """
    result = await loan_service.repay(
        session,
        user,
        payload.amount,
        ip=get_client_ip(request),
    )
    await session.commit()

    message = (
        f"已还清，冻结利息 {money(result.interest_frozen)}"
        if result.is_cleared
        else f"剩余本金 {money(result.loan.remaining)}"
    )

    out = LoanRepayOut(
        loan=_to_loan_out(result.loan),
        paid_principal=money(result.paid_principal),
        paid_interest=money(result.paid_interest),
        balance_after=money(result.balance_after),
        is_cleared=result.is_cleared,
        message=message,
        unlocked=_to_unlocked(result.unlocked),
    )
    return out

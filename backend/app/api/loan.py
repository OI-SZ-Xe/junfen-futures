# 文件路径: backend/app/api/loan.py
# 用途: 贷款路由 —— 借款、还款、贷款状态。
#
# ⚠️ 当前状态：接口骨架（部分可用）
# ------------------------------------------------------------------
# 按你的要求，loan **服务层**（services/loan.py）尚未实现，因此：
#   · GET  /api/loan/status  → **已实现**（纯读取：查贷款 + 复用 loan_task 的计息函数）
#   · POST /api/loan/borrow  → 骨架，返回 501 + TODO（等待 services/loan.py）
#   · POST /api/loan/repay   → 骨架，返回 501 + TODO（等待 services/loan.py）
#
# 为什么 /status 可以先做：
#   它不需要任何业务写入，只需要「查当前贷款」+「算应付利息」，
#   而后者已有现成实现（tasks/loan_task.calculate_interest，与定时任务同一套口径）。
#   这样前端现在就能把贷款面板的展示部分做完，只剩两个按钮等后端。
#
# 为什么 borrow / repay 不顺手实现：
#   它们的规则密度很高（上限 200000、大额限时 1 小时、先还本金、本金还完利息冻结、
#   还款超额、逾期强平联动……），且必须与 services/loan.py 保持**唯一真源**。
#   在 API 层临时写一份，等 services/loan.py 落地时必然产生两份口径，
#   这正是本项目一直避免的坑（参见决策 T5 与 market/position 的价格委托改造）。
#   因此这里明确返回 501，而不是给一个「看起来能用但规则可能错」的实现。
#
# 待实现清单（TODO，实现 services/loan.py 时逐条落实）：
#   [ ] 借款上限：amount ≤ settings.LOAN_MAX(200000)，超出抛 LoanLimitExceededError
#   [ ] 同时最多一笔 active 贷款（已在 services.auth / models.loan 注释中约定）
#   [ ] 大额借款：amount > settings.LOAN_DUE_THRESHOLD(100000) 时
#       due_at = borrowed_at + settings.LOAN_DUE_SECONDS(3600)
#   [ ] 借款即时到账：user.balance += amount
#   [ ] 还款先扣本金 remaining，扣到 0 后利息冻结（不再增长）
#   [ ] 还款金额 > 总欠款 时抛 LoanRepayExceededError
#   [ ] 还清时 status → repaid、写 repaid_at
#   [ ] 写 audit_logs（action="borrow" / "repay"）
#   [ ] 逾期（due_at 已过）时由 tasks/loan_task 触发 force_liquidate_for_loan（已就绪）

from __future__ import annotations

import logging
from typing import Optional

from fastapi import APIRouter, status
from sqlalchemy import select

from app.api.deps import CurrentUser, DbSession
from app.core.config import get_settings
from app.core.exceptions import AppException
from app.models.base import LoanStatus
from app.models.loan import Loan
from app.schemas.loan import (
    LoanBorrowRequest,
    LoanOut,
    LoanRepayRequest,
    LoanRepayResponse,
    LoanStatusResponse,
)
from app.services.position import money, now_utc
from app.tasks.loan_task import calculate_interest

logger = logging.getLogger(__name__)
settings = get_settings()

router = APIRouter(prefix="/loan", tags=["贷款"])

# 未实现功能的错误码（前端可按此码显示「敬请期待」而不是报错弹窗）
CODE_NOT_IMPLEMENTED: str = "NOT_IMPLEMENTED"


def _not_implemented(feature: str) -> AppException:
    """构造「功能尚未实现」的异常（501 Not Implemented）。

    用 501 而不是 400/500：语义精确，且不会污染监控里的「客户端错误」告警。
    """
    return AppException(
        f"{feature} 尚未实现（等待 services/loan.py 落地）",
        code=CODE_NOT_IMPLEMENTED,
        status_code=status.HTTP_501_NOT_IMPLEMENTED,
        detail={"feature": feature, "depends_on": "app/services/loan.py"},
    )


async def _get_active_loan(session, user_id: int) -> Optional[Loan]:
    """取当前用户未还清的贷款（最多一笔）。"""
    stmt = (
        select(Loan)
        .where(Loan.user_id == user_id, Loan.status == LoanStatus.ACTIVE)
        .order_by(Loan.id.desc())
    )
    return (await session.execute(stmt)).scalars().first()


def _to_loan_out(loan: Loan) -> LoanOut:
    """ORM → 响应模型（补上 total_debt 这个计算字段）。"""
    out = LoanOut.model_validate(loan)
    out.total_debt = money(loan.remaining + loan.interest)
    return out


# ===========================================================================
# 贷款状态（已实现）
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
    """查询贷款状态。

    利息口径与定时任务完全一致（复用 tasks.loan_task.calculate_interest）：
    按剩余本金计息、重算而非累加。这样前端看到的数字与到期实际扣款不会出现偏差。
    """
    loan = await _get_active_loan(session, user.id)

    max_amount = money(settings.LOAN_MAX)
    due_threshold = money(settings.LOAN_DUE_THRESHOLD)

    if loan is None:
        return LoanStatusResponse(
            has_loan=False,
            loan=None,
            accrued_interest=money(0),
            total_debt=money(0),
            due_at=None,
            is_overdue=False,
            seconds_left=None,
            max_amount=max_amount,
            interest_rate=settings.LOAN_INTEREST_RATE,
            interest_interval_s=settings.LOAN_INTEREST_INTERVAL_S,
            due_threshold=due_threshold,
            due_seconds=settings.LOAN_DUE_SECONDS,
        )

    # 用「当前时间」重算利息：定时任务每 30 秒跑一次，中间查询时利息可能是旧的，
    # 这里重算一次，保证玩家看到的永远是此刻真实应付金额
    now = now_utc()
    accrued = calculate_interest(loan, now)

    seconds_left: Optional[int] = None
    if loan.due_at is not None:
        # due_at 是 naive UTC，用 naive UTC 相减，避免 aware/naive 混用报错
        seconds_left = int((loan.due_at - now).total_seconds())

    return LoanStatusResponse(
        has_loan=True,
        loan=_to_loan_out(loan),
        accrued_interest=accrued,
        total_debt=money(loan.remaining + accrued),
        due_at=loan.due_at,
        is_overdue=loan.is_overdue(now),
        seconds_left=seconds_left,
        max_amount=max_amount,
        interest_rate=settings.LOAN_INTEREST_RATE,
        interest_interval_s=settings.LOAN_INTEREST_INTERVAL_S,
        due_threshold=due_threshold,
        due_seconds=settings.LOAN_DUE_SECONDS,
    )


# ===========================================================================
# 借款（骨架）
# ===========================================================================
@router.post(
    "/borrow",
    response_model=LoanOut,
    status_code=status.HTTP_201_CREATED,
    summary="借款（尚未实现）",
    description="⚠️ 骨架接口：等待 services/loan.py 落地后启用。当前固定返回 501。",
)
async def borrow(
    payload: LoanBorrowRequest,
    user: CurrentUser,
    session: DbSession,
) -> LoanOut:
    """借款（TODO：见文件头的待实现清单）。"""
    raise _not_implemented("借款")


# ===========================================================================
# 还款（骨架）
# ===========================================================================
@router.post(
    "/repay",
    response_model=LoanRepayResponse,
    summary="还款（尚未实现）",
    description="⚠️ 骨架接口：等待 services/loan.py 落地后启用。当前固定返回 501。",
)
async def repay(
    payload: LoanRepayRequest,
    user: CurrentUser,
    session: DbSession,
) -> LoanRepayResponse:
    """还款（TODO：见文件头的待实现清单）。"""
    raise _not_implemented("还款")

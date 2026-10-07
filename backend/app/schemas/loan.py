# 文件路径: backend/app/schemas/loan.py
# 用途: 贷款（借款 / 还款 / 状态）的请求与响应模型。
#
# 设计说明
# ------------------------------------------------------------------
# 【为什么金额上限不在 schema 里写死 200000】
#   「最高借款 200000」是**业务规则**（settings.LOAN_MAX），不是参数格式。
#   若在 schema 里写死，日后把上限调成 300000 就得改两处（配置 + schema），
#   而且改了还被 schema 挡住。因此 schema 只校验「正数」，
#   上限由 loan 服务读 settings 判断（超限抛 LoanLimitExceededError → 400）。
#
# 【利息口径】
#   本文件的状态响应复用 tasks.loan_task.calculate_interest() 的结果，
#   即「按剩余本金 remaining 计息、重算而非累加」，与 loan_task 完全一致，
#   不在 schema 层另算一套（否则会与定时任务算出的数字对不上）。

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Optional

from pydantic import Field

from app.models.base import LoanStatus
from app.schemas.common import Money, OrmModel

__all__ = ["LoanBorrowRequest", "LoanRepayRequest", "LoanOut", "LoanStatusResponse", "LoanRepayResponse"]


class LoanBorrowRequest(OrmModel):
    """POST /api/loan/borrow 请求体。"""

    amount: Decimal = Field(gt=0, description="借款金额；上限由服务层按 settings.LOAN_MAX 校验")


class LoanRepayRequest(OrmModel):
    """POST /api/loan/repay 请求体。"""

    amount: Decimal = Field(gt=0, description="还款金额；先还本金，本金还完利息冻结")


class LoanOut(OrmModel):
    """一笔贷款的完整信息。"""

    id: int
    user_id: int
    principal: Money = Field(description="原始本金")
    remaining: Money = Field(description="剩余未还本金")
    interest: Money = Field(description="累计未付利息")
    total_debt: Money = Field(description="总欠款 = 剩余本金 + 未付利息")
    borrowed_at: datetime
    due_at: Optional[datetime] = Field(default=None, description="应还期限（大额借款为借款 + 1 小时）")
    repaid_at: Optional[datetime] = Field(default=None, description="还清时间")
    status: LoanStatus = Field(description="active / repaid")


class LoanStatusResponse(OrmModel):
    """GET /api/loan/status 的返回。"""

    has_loan: bool = Field(description="当前是否有未还清的贷款")
    loan: Optional[LoanOut] = Field(default=None, description="当前贷款；无则为 null")
    accrued_interest: Money = Field(description="按当前时间重算出的应付利息")
    total_debt: Money = Field(description="当前总欠款")
    due_at: Optional[datetime] = Field(default=None, description="应还期限")
    is_overdue: bool = Field(description="是否已逾期（due_at 已过且未还清）")
    seconds_left: Optional[int] = Field(
        default=None, description="距应还期限的剩余秒数；无期限时为 null，已逾期为负"
    )

    # ---- 规则参数（前端展示规则说明与进度条用，全部取自 settings） ----
    max_amount: Money = Field(description="可借款上限")
    interest_rate: float = Field(description="每期利率（如 0.05 表示 5%）")
    interest_interval_s: int = Field(description="计息周期（秒）")
    due_threshold: Money = Field(description="大额借款阈值（超过则限时还清）")
    due_seconds: int = Field(description="大额借款的还款期限（秒）")


class LoanRepayResponse(OrmModel):
    """还款结果。"""

    loan: LoanOut = Field(description="还款后的贷款状态")
    paid_principal: Money = Field(description="本次偿还的本金")
    paid_interest: Money = Field(description="本次偿还的利息")
    balance_after: Money = Field(description="还款后余额")
    is_cleared: bool = Field(description="是否已还清")
    message: str = Field(default="")

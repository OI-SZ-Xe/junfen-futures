# 文件路径: backend/app/tasks/loan_task.py
# 用途: 贷款调度任务 —— 计算 active 贷款的利息，并检查大额借款是否逾期。
#
# 设计说明（设计文档 10.2 利息计算 / 10.4 逾期检查）
# ------------------------------------------------------------------
#   利息：每 30 秒一期，**单利** 5%
#         interest = 剩余本金 × 5% × 已过期数
#   逾期：大额借款（> 100000）在借款时写入了 due_at = 借款时间 + 1 小时，
#         超过 due_at 仍未还清 → 强制平仓（force_liquidate_for_loan）
#
# 【利息是「重算」而不是「累加」】
#   设计文档 10.2 的 calculate_interest 返回的是**自借款以来的累计利息**，
#   而不是「本期增量」。因此每轮都直接覆盖 loan.interest，而不是 += 。
#   这带来一个好处：任务重跑、重复执行、或服务器重启后补跑，结果都完全一致
#   （幂等），不会因为多跑了一次就多收利息。
#
# 【本金还完后利息冻结】
#   剩余本金 ≤ 0 时 calculate_interest 直接返回现有 interest，不再增长
#   （文字版 8.3：「如果本金还完，利息冻结」）。
#
# ⚠️ 两处需要你知悉的口径（均登记在 docs/08 待确认清单）
#   1) 计息基数用**剩余本金 remaining**（照设计文档 10.2 伪代码）。
#      若你想改为按原始本金 principal 计息，改 calculate_interest 一行即可。
#   2) 逾期扫描间隔按你的要求设为 1 小时（OVERDUE_CHECK_INTERVAL_S），
#      但 due_at 恰好是「借款 + 1 小时」，因此最坏情况可能晚扫描近 1 小时
#      才触发强平。若要准时，把该常量改为 30（与利息任务同频）即可。

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Any, Dict, List, Optional

from sqlalchemy import select

from app.core.config import get_settings
from app.core.database import session_scope
from app.core.db_guard import db_available_now, run_db_task
from app.models.base import LoanStatus
from app.models.loan import Loan
from app.models.user import User
from app.services.engine import now_ms
from app.services.liquidation import force_liquidate_for_loan
from app.services.position import money, now_utc

logger = logging.getLogger(__name__)

__all__ = [
    "OVERDUE_CHECK_INTERVAL_S",
    "LoanInterestSummary",
    "LoanTaskStats",
    "calculate_interest",
    "run_loan_interest",
    "run_overdue_check",
    "run_loan_task",
    "reset_loan_state",
]

settings = get_settings()

# 逾期扫描间隔（秒）。按用户要求为 1 小时；见文件头说明 2 的提醒。
OVERDUE_CHECK_INTERVAL_S: int = 3600


# ===========================================================================
# 调度状态
# ===========================================================================
_last_overdue_check_ms: int = 0
_ready: bool = False


def reset_loan_state() -> None:
    """重置调度状态（测试用）。"""
    global _last_overdue_check_ms, _ready
    _last_overdue_check_ms = 0
    _ready = False


# ===========================================================================
# 纯计算：利息
# ===========================================================================
def calculate_interest(loan: Loan, now: Optional[datetime] = None) -> Decimal:
    """计算贷款的**累计**应付利息（设计文档 10.2）。

    :param loan: 贷款对象
    :param now:  当前时间（naive UTC）；None 表示取当前时间
    :return: 自借款以来的累计利息（4 位小数）

    公式：interest = 剩余本金 × 5% × 已过期数
      已过期数 = int(已过秒数 ÷ 30)

    边界处理：
      · 剩余本金 ≤ 0 → 返回现有 interest（本金还完，利息冻结）
      · 时间未过满一期，或 now 早于借款时间（时钟回拨）→ 返回 0
    """
    if loan.remaining <= 0:
        return money(loan.interest)

    moment = now_utc() if now is None else now
    elapsed_s = (moment - loan.borrowed_at).total_seconds()
    if elapsed_s <= 0:
        return Decimal("0.0000")

    interval_s = settings.LOAN_INTEREST_INTERVAL_S
    periods = int(elapsed_s // interval_s)
    if periods <= 0:
        return Decimal("0.0000")

    rate = Decimal(str(settings.LOAN_INTEREST_RATE))
    return money(loan.remaining * rate * Decimal(periods))


def _is_loan_overdue(loan: Loan, now: datetime) -> bool:
    """该贷款在给定时刻是否已逾期（模型自带 is_overdue，这里做一次状态保护）。"""
    return loan.status == LoanStatus.ACTIVE and loan.is_overdue(now)


# ===========================================================================
# 结果对象
# ===========================================================================
@dataclass
class LoanInterestSummary:
    """一次计息的结果。"""

    scanned: int = 0           # 扫描到的 active 贷款数
    updated: int = 0           # 利息发生变化的笔数
    total_interest: Decimal = Decimal("0.0000")  # 当前全部贷款的累计利息合计
    total_debt: Decimal = Decimal("0.0000")      # 当前全部贷款的总欠款合计
    marked_repaid: int = 0      # 被补标为已还清的笔数（防御性）

    def as_dict(self) -> Dict[str, Any]:
        return {
            "scanned": self.scanned,
            "updated": self.updated,
            "total_interest": float(self.total_interest),
            "total_debt": float(self.total_debt),
            "marked_repaid": self.marked_repaid,
        }


@dataclass
class LoanTaskStats:
    """一次贷款调度执行的统计。"""

    interest: LoanInterestSummary = field(default_factory=LoanInterestSummary)
    overdue_scanned: int = 0                  # 本次扫描到的逾期贷款数
    liquidated_users: List[int] = field(default_factory=list)  # 因逾期被强平的用户
    errors: List[str] = field(default_factory=list)
    # 因 DB 不可用/被关闭而跳过的步骤（降级运行，不算错误）
    db_skipped: List[str] = field(default_factory=list)

    def as_dict(self) -> Dict[str, Any]:
        return {
            "interest": self.interest.as_dict(),
            "overdue_scanned": self.overdue_scanned,
            "liquidated_users": list(self.liquidated_users),
            "db_skipped": list(self.db_skipped),
            "errors": list(self.errors),
        }


# ===========================================================================
# 计息
# ===========================================================================
async def run_loan_interest() -> LoanInterestSummary:
    """为所有 active 贷款重算利息（带快速失败保护）。

    :return: LoanInterestSummary（DB 不可用时返回空汇总，即全部计数为 0）

    本函数是**薄外层**：DB 不可用时 2s 内返回空结果并熔断，
    不会把调度器拖住。实际逻辑见 _run_loan_interest_job。
    """
    result = await run_db_task(_run_loan_interest_job, label="loan.interest", fallback=None)
    return result if result is not None else LoanInterestSummary()


async def _run_loan_interest_job() -> LoanInterestSummary:
    """计息的实际执行体（设计文档 10.2）。

    幂等：同一时刻重复执行结果一致（因为利息是重算而非累加）。
    """
    summary = LoanInterestSummary()
    now = now_utc()

    async with session_scope() as session:
        stmt = select(Loan).where(Loan.status == LoanStatus.ACTIVE)
        loans: List[Loan] = list((await session.execute(stmt)).scalars().all())
        summary.scanned = len(loans)

        for loan in loans:
            interest = calculate_interest(loan, now)
            if interest != loan.interest:
                loan.interest = interest
                summary.updated += 1

            # 防御性补标：本金已还完但状态没跟上（例如手工改库）时纠正
            if loan.remaining <= 0 and loan.status == LoanStatus.ACTIVE:
                loan.status = LoanStatus.REPAID
                if loan.repaid_at is None:
                    loan.repaid_at = now
                summary.marked_repaid += 1
                logger.info("贷款 %s 本金已还清，状态补标为 repaid", loan.id)
                continue

            summary.total_interest += loan.interest
            summary.total_debt += loan.remaining + loan.interest

    summary.total_interest = money(summary.total_interest)
    summary.total_debt = money(summary.total_debt)
    return summary


# ===========================================================================
# 逾期检查
# ===========================================================================
async def run_overdue_check() -> List[int]:
    """检查逾期的贷款并强制平仓（带快速失败保护）。

    :return: 被强平的用户 ID 列表（DB 不可用时为空列表）

    本函数是**薄外层**：DB 不可用时 2s 内返回空列表并熔断。
    实际逻辑见 _run_overdue_check_job。
    """
    result = await run_db_task(_run_overdue_check_job, label="loan.overdue", fallback=None)
    return [] if result is None else result


async def _run_overdue_check_job() -> List[int]:
    """逾期强平的实际执行体（设计文档 10.4）。

    判定：status='active' 且 due_at 不为空且 due_at ≤ 现在。
    大额借款（> 100000）在借款时就写入了 due_at，小额借款的 due_at 为 NULL，
    因此这里无需再判断金额门槛 —— 金额条件已经在写 due_at 时固化了。
    """
    liquidated: List[int] = []
    now = now_utc()

    async with session_scope() as session:
        stmt = select(Loan).where(
            Loan.status == LoanStatus.ACTIVE,
            Loan.due_at.is_not(None),
            Loan.due_at <= now,
        )
        loans: List[Loan] = list((await session.execute(stmt)).scalars().all())

        for loan in loans:
            user = await session.get(User, loan.user_id)
            if user is None:
                continue

            try:
                result = await force_liquidate_for_loan(session, user)
            except Exception as exc:  # noqa: BLE001 - 单个用户失败不影响其他
                logger.error("贷款逾期强平失败 loan=%s user=%s: %s", loan.id, loan.user_id, exc)
                continue

            liquidated.append(loan.user_id)
            logger.warning(
                "贷款逾期强平：user=%s loan=%s 逾期于 %s，平仓 %d 笔，余额 %s",
                loan.user_id,
                loan.id,
                loan.due_at,
                len(result.closed),
                result.balance_after,
            )

    return liquidated


# ===========================================================================
# 调度入口
# ===========================================================================
async def run_loan_task() -> LoanTaskStats:
    """执行一次贷款任务（由调度器每 30 秒调用一次）。

    流程：
      1) 每轮都计息（每 30 秒正好一期）
      2) 逾期扫描按 OVERDUE_CHECK_INTERVAL_S 节流（默认 1 小时一次）

    本函数**永不抛异常**：任何失败都会被捕获并记录，让调度器继续运行。
    """
    global _last_overdue_check_ms, _ready

    stats = LoanTaskStats()
    now = now_ms()

    # ---- 首次运行：对齐逾期扫描计时基准 ----
    if not _ready:
        _last_overdue_check_ms = now
        _ready = True
        logger.info("贷款调度已初始化：利息每 %d 秒重算，逾期每 %d 秒扫描", 30, OVERDUE_CHECK_INTERVAL_S)
        # 首次仍执行一次计息，让利息尽快反映到账面上
    # ---- 1) 计息 ----
    try:
        stats.interest = await run_loan_interest()
        if not db_available_now():
            # DB 不可用 → run_loan_interest 返回的是空汇总，记为降级而非错误
            stats.db_skipped.append("interest")
        elif stats.interest.updated:
            logger.info(
                "贷款计息完成：扫描 %d 笔，更新 %d 笔，利息合计 %s，总欠款 %s",
                stats.interest.scanned,
                stats.interest.updated,
                stats.interest.total_interest,
                stats.interest.total_debt,
            )
    except Exception as exc:  # noqa: BLE001 - 非连接类异常（业务/代码缺陷）
        logger.exception("贷款计息失败: %s", exc)
        stats.errors.append("interest")

    # ---- 2) 逾期扫描（按间隔节流）----
    if now - _last_overdue_check_ms >= OVERDUE_CHECK_INTERVAL_S * 1000:
        _last_overdue_check_ms = now
        try:
            stats.liquidated_users = await run_overdue_check()
            stats.overdue_scanned = len(stats.liquidated_users)
            if not db_available_now():
                stats.db_skipped.append("overdue")
        except Exception as exc:  # noqa: BLE001
            logger.exception("贷款逾期检查失败: %s", exc)
            stats.errors.append("overdue")

    return stats

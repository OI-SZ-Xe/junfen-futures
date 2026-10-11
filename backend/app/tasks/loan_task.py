# 文件路径: backend/app/tasks/loan_task.py
# 用途: 贷款调度任务 —— 重算 active 贷款的利息，并检查大额借款是否逾期。
#
# 【本文件只做「调度」这一件事】
#   计息与逾期检查的**业务实现全部在 services/loan.py**：
#     · compute_interest / calculate_interest —— 累计利息（P2：按 remaining 计息，重算不累加）
#     · check_overdue                          —— 逾期强制平仓 + 上天台
#   本文件负责：定时触发、间隔节流、统计与降级保护（DB 不可用时不拖住调度器）。
#
#   为什么要这样分层（这是本项目反复踩到的一类问题的根治办法）：
#     计息口径必须**唯一**。若 API 查状态、定时任务、还款时各算一次，
#     三者中最容易出问题的是「定时任务与还款算出的数字不一致」——
#     玩家会看到「应付 100，实际扣了 110」。因此口径代码只留一份（services/loan），
#     本文件与 api/loan.py 都调它。（同类改造见 market/position 的价格委托，
#     以及决策 T5「服务层不 commit」的由来。）
#
# 【利息是「重算」而不是「累加」】
#   设计文档 10.2 的 calculate_interest 返回**自借款以来的累计利息**，
#   因此每轮直接覆盖 loan.interest。好处：任务重跑/补跑结果完全一致（幂等），
#   不会因为多跑一次就多收利息。
#
# 【两处需要你知道的口径（均已在 docs/08 登记）】
#   1) 计息基数 = 剩余本金 remaining —— **P2 已由用户确认**
#   2) 逾期扫描间隔按用户要求为 1 小时（OVERDUE_CHECK_INTERVAL_S），
#      而 due_at 恰好是「借款 + 1 小时」，因此最坏情况可能晚扫描近 1 小时
#      才触发强平。若要准时，把该常量改为 30（与利息任务同频）即可。
#
# 【★ 频道资金独立（第二批）：本文件为什么**一行都不用改**】
#   需求文档写的是「tasks/loan_task.py：只处理 Mode A（channel_id IS NULL）的贷款」。
#   实测结论：**本文件本来就只处理 Mode A**，而且不是靠 if 判断，
#   是靠**表结构**保证的：
#     · `loans` 表**没有 channel_id 列**（见 models/loan.py）——
#       贷款从建模起就是大厅专有的业务；
#     · 因此 `select(Loan).where(Loan.status == ACTIVE)` 拿到的每一笔
#       都天然是 Mode A 的。
#   而 D1（频道内不支持贷款）在**服务层**卡住入口（services/loan.borrow
#   的第一行），所以也不可能产生频道贷款。
#
#   ⚠️ 因此这里**刻意不加** `where(Loan.channel_id.is_(None))` 这种条件：
#      加一个永远为真、且引用不存在列的条件是**假防护** ——
#      它看上去在防一件事，实际上写错也发现不了（列不存在会直接报错，
#      或者更糟：将来真加了列却忘了同步这里）。
#      “没有频道贷款”这件事由上面两条（表结构 + 服务层守卫）保证，
#      并已在 tests/test_channel_account.py 里测了服务层那一半。
#
#   ★ 真正受频道影响的是**强平**：逾期强平（services/liquidation
#     .force_liquidate_for_loan）会把该用户的**全部**持仓平掉 ——
#     包括频道里的仓。这是有意的：还债靠的是总资产，属于整局叙事，
#     不是某个沙盒房间的事（详见该函数的说明）。

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Dict, List

from sqlalchemy import select

from app.core.config import get_settings
from app.core.database import session_scope
from app.core.db_guard import db_available_now, run_db_task
from app.models.base import LoanStatus
from app.models.loan import Loan
from app.services.engine import now_ms
from app.services.loan import (
    OverdueResult,
    calculate_interest,
    check_overdue as service_check_overdue,
)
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
            # ★ 利息计算唯一真源：services.loan.calculate_interest
            interest = calculate_interest(loan, now)
            if interest != loan.interest:
                loan.interest = interest
                summary.updated += 1

            # 防御性补标：本金已还完但状态没跟上（例如手工改库 / 旧数据）时纠正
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


async def run_loan_interest() -> LoanInterestSummary:
    """为所有 active 贷款重算利息（带快速失败保护）。

    :return: LoanInterestSummary（DB 不可用时返回空汇总，即全部计数为 0）

    本函数是**薄外层**：DB 不可用时 2s 内返回空结果并熔断，不会把调度器拖住。
    """
    result = await run_db_task(_run_loan_interest_job, label="loan.interest", fallback=None)
    return result if result is not None else LoanInterestSummary()


# ===========================================================================
# 逾期检查
# ===========================================================================
async def _run_overdue_check_job() -> OverdueResult:
    """逾期检查的实际执行体。

    ★ 业务实现唯一真源：services.loan.check_overdue
      （它内部会调 liquidation.force_liquidate_for_loan 并处理天台记录与成就）
    """
    async with session_scope() as session:
        result = await service_check_overdue(session)
    return result


async def run_overdue_check() -> OverdueResult:
    """检查逾期的贷款并强制平仓（带快速失败保护）。

    :return: OverdueResult（DB 不可用时返回空结果）

    保留这个返回类型（而不是退回 list）的原因：
      LiquidateResult 里的「去向（布吉/留实验/上天台）」与天台记录 ID 对排查很有价值，
      调度统计与日志都用得上；同时 result.liquidated_users 保持了与旧接口的兼容。
    """
    result = await run_db_task(_run_overdue_check_job, label="loan.overdue", fallback=None)
    return result if result is not None else OverdueResult()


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
        logger.info(
            "贷款调度已初始化：利息每 %d 秒重算，逾期每 %d 秒扫描",
            settings.LOAN_INTEREST_INTERVAL_S,
            OVERDUE_CHECK_INTERVAL_S,
        )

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
            overdue = await run_overdue_check()
            stats.overdue_scanned = overdue.checked
            stats.liquidated_users = overdue.liquidated_users
            stats.errors.extend(overdue.errors)
            if not db_available_now():
                stats.db_skipped.append("overdue")
        except Exception as exc:  # noqa: BLE001
            logger.exception("贷款逾期检查失败: %s", exc)
            stats.errors.append("overdue")

    return stats

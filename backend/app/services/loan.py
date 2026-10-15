# 文件路径: backend/app/services/loan.py
# 用途: 贷款服务 —— 借款、计息、还款、逾期检查、状态查询。
#
# 规则原文（设计文档 8 贷款系统 / 10 贷款系统 / 文字版 8）
# ------------------------------------------------------------------
#   · 最高借款 200000（settings.LOAN_MAX）
#   · 同一用户同一时刻最多一笔未还清贷款（必须先还完才能再借）
#   · 每 30 秒计一次息，5% 单利（LOAN_INTEREST_INTERVAL_S / LOAN_INTEREST_RATE）
#   · 【P2 已确认】计息基数 = **剩余未还本金 remaining**
#     理由：与「本金还完就不增加利息」的语义一致，是自然结果
#   · 先还本金：remaining 递减到 0 之后利息冻结，不再增长
#   · 借款 > 100000（LOAN_DUE_THRESHOLD）→ due_at = 借款时间 + 1 小时
#   · 逾期 → 强制平仓（liquidation.force_liquidate_for_loan）
#
# 【利息是「重算」而不是「累加」】
#   设计文档 10.2 的 calculate_interest 返回**自借款以来的累计利息**。
#   因此每次都直接用计算结果覆盖 loan.interest，而不是 += 。
#   好处：任务重跑 / 重试 / 服务器重启后补跑，结果完全一致（幂等），
#         不会因为多跑一次就多收利息。
#
# 【事务边界（规则 T5）】
#   本模块所有写函数**只 flush，不 commit**，事务交给调用方（API / 定时任务）。
#   原因：借款、还款、逾期强平都是「多步写操作」（改余额 + 写贷款 + 写审计 + 解锁成就），
#         必须整体原子提交，否则会出现「扣了钱但没还上」这类不可修复的脏数据。
#
# 【两处需要你知悉的语义选择（已登记 docs/08 待确认清单）】
#   1) 「本金归零 → 利息冻结」按字面实现为：remaining 归零即 status → repaid，
#      此时**剩余的未付利息不再追讨**（冻结 = 停止增长并结清）。
#      依据：用户明确要求「本金归零 → 利息冻结，status 置 repaid」，
#            且既有 loan_task 的防御性补标逻辑（remaining=0 → repaid）与此一致。
#   2) 逾期强平后**不自动从余额划扣还款**（设计文档未规定自动划扣）。
#      为避免同一笔逾期贷款每次扫描都重复写「上天台」记录，
#      处理完把 due_at 置空作为「已处理」标记（见 _mark_loan_handled）。
#      若你希望逾期后自动划扣还款，改 check_overdue 里的一处即可。

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, Dict, List, Mapping, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.exceptions import (
    AppException,
    ErrorCode,
    InsufficientBalanceError,
    LoanAlreadyActiveError,
    LoanLimitExceededError,
    LoanNotFoundError,
    # ★ D1：频道内不支持贷款（borrow / repay / get_loan_status 三个入口都会抛它）
    LoanNotAvailableInChannelError,
    LoanRepayExceededError,
)
from app.models.audit import AuditLog
from app.models.base import LoanStatus
from app.models.loan import Loan
from app.models.user import User
from app.services.achievement import (
    EVENT_LIQUIDATION,
    EVENT_LOAN,
    EVENT_REPAY,
    UnlockedAchievement,
    safe_check_achievements,
)
from app.services.position import money, now_utc
from app.services.trade import get_active_loan

logger = logging.getLogger(__name__)

__all__ = [
    "BorrowResult",
    "RepayResult",
    "LoanStatusInfo",
    "OverdueItem",
    "OverdueResult",
    "compute_interest",
    "calculate_interest",
    "interest_periods",
    "borrow",
    "repay",
    "check_overdue",
    "get_loan_status",
    "get_active_loan",
]

settings = get_settings()


# ===========================================================================
# 纯计算：利息（P2：按剩余本金 remaining 计息）
# ===========================================================================
def interest_periods(borrowed_at: datetime, now: datetime) -> int:
    """已过的计息周期数 = floor((now − borrowed_at) / 30 秒)。

    :return: 周期数（整数）；时刻未到或时钟回拨时返回 0
    """
    elapsed_s = (now - borrowed_at).total_seconds()
    if elapsed_s <= 0:
        return 0
    interval_s = settings.LOAN_INTEREST_INTERVAL_S
    if interval_s <= 0:  # 防御：配置写错时不应该除零
        return 0
    return int(elapsed_s // interval_s)


def compute_interest(
    remaining: Any,
    borrowed_at: datetime,
    now: Optional[datetime] = None,
    *,
    frozen_interest: Any = None,
) -> Decimal:
    """单利计算（纯函数，不依赖 ORM，便于单测）。

    公式：利息 = 剩余本金 × 每期利率 × 已过周期数

    :param remaining:       剩余未还本金
    :param borrowed_at:     借款时间（naive UTC）
    :param now:             当前时间；None 表示取当前时间
    :param frozen_interest: 已冻结的利息；remaining ≤ 0 时原样返回它（利息冻结）
    :return: 累计应付利息（4 位小数）

    边界：
      · remaining ≤ 0 → 利息冻结，返回 frozen_interest（或 0）
      · 未过满一期 → 0
    """
    remaining_amount = money(remaining)
    if remaining_amount <= 0:
        # 本金还完，利息冻结：不再增长，也不再按新数值重算
        return money(frozen_interest) if frozen_interest is not None else Decimal("0.0000")

    moment = now_utc() if now is None else now
    periods = interest_periods(borrowed_at, moment)
    if periods <= 0:
        return Decimal("0.0000")

    rate = Decimal(str(settings.LOAN_INTEREST_RATE))
    return money(remaining_amount * rate * Decimal(periods))


def calculate_interest(loan: Loan, now: Optional[datetime] = None) -> Decimal:
    """计算一笔贷款的**累计**应付利息（ORM 包装，设计文档 10.2）。

    这是项目内计息的**唯一真源**：
    · tasks/loan_task.py 的计息任务调它
    · api/loan.py 的 /status 查询调它（保证玩家看到的与到期扣款一致）
    · repay() 还款前调它（确保按最新时间收息）
    """
    return compute_interest(
        loan.remaining,
        loan.borrowed_at,
        now,
        frozen_interest=loan.interest if loan.remaining <= 0 else None,
    )


# ===========================================================================
# 结果对象
# ===========================================================================
@dataclass
class BorrowResult:
    """一次借款的结果。"""

    loan: Loan
    amount: Decimal
    balance_after: Decimal
    due_at: Optional[datetime]
    unlocked: List[UnlockedAchievement] = field(default_factory=list)

    def as_dict(self) -> Dict[str, Any]:
        return {
            "loan_id": self.loan.id,
            "amount": float(self.amount),
            "balance_after": float(self.balance_after),
            "due_at": self.due_at.isoformat() if self.due_at else None,
            "unlocked": [item.as_dict() for item in self.unlocked],
        }


@dataclass
class RepayResult:
    """一次还款的结果。"""

    loan: Loan
    amount: Decimal                 # 本次请求的还款金额
    paid_principal: Decimal         # 其中偿还的本金
    paid_interest: Decimal          # 其中偿还的利息
    balance_after: Decimal          # 还款后余额
    is_cleared: bool                # 是否已还清（remaining 归零）
    interest_frozen: Decimal        # 冻结/免除的未付利息（还清时未付部分）
    unlocked: List[UnlockedAchievement] = field(default_factory=list)

    def as_dict(self) -> Dict[str, Any]:
        return {
            "loan_id": self.loan.id,
            "amount": float(self.amount),
            "paid_principal": float(self.paid_principal),
            "paid_interest": float(self.paid_interest),
            "balance_after": float(self.balance_after),
            "is_cleared": self.is_cleared,
            "interest_frozen": float(self.interest_frozen),
            "unlocked": [item.as_dict() for item in self.unlocked],
        }


@dataclass
class LoanStatusInfo:
    """贷款状态快照（供 API 组装响应）。"""

    has_loan: bool
    loan: Optional[Loan]
    accrued_interest: Decimal       # 按「当前时间」重算出的应付利息
    total_debt: Decimal             # 剩余本金 + 应付利息
    due_at: Optional[datetime]
    is_overdue: bool
    seconds_left: Optional[int]     # 距期限剩余秒数；无期限为 None，已逾期为负

    def as_dict(self) -> Dict[str, Any]:
        return {
            "has_loan": self.has_loan,
            "loan_id": self.loan.id if self.loan else None,
            "remaining": float(self.loan.remaining) if self.loan else 0.0,
            "accrued_interest": float(self.accrued_interest),
            "total_debt": float(self.total_debt),
            "due_at": self.due_at.isoformat() if self.due_at else None,
            "is_overdue": self.is_overdue,
            "seconds_left": self.seconds_left,
        }


@dataclass
class OverdueItem:
    """一笔逾期贷款的处理结果。"""

    user_id: int
    loan_id: int
    closed_count: int               # 被强制平掉的持仓数
    balance_after: Decimal          # 强平后余额
    action_code: Optional[str]      # buji / stay / rooftop
    rooftop_id: Optional[int]       # 写下的上天台记录 ID（未上天台为 None）
    due_at: Optional[datetime]      # 处理前的应还期限（供日志与排查）

    def as_dict(self) -> Dict[str, Any]:
        return {
            "user_id": self.user_id,
            "loan_id": self.loan_id,
            "closed_count": self.closed_count,
            "balance_after": float(self.balance_after),
            "action_code": self.action_code,
            "rooftop_id": self.rooftop_id,
            "due_at": self.due_at.isoformat() if self.due_at else None,
        }


@dataclass
class OverdueResult:
    """一次逾期检查的结果。"""

    checked: int = 0                            # 扫描到的逾期贷款数
    handled: List[OverdueItem] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)

    @property
    def liquidated_users(self) -> List[int]:
        """被强平的用户 ID 列表（保持与 tasks/loan_task 既有接口兼容）。"""
        return [item.user_id for item in self.handled]

    def as_dict(self) -> Dict[str, Any]:
        return {
            "checked": self.checked,
            "handled": [item.as_dict() for item in self.handled],
            "liquidated_users": self.liquidated_users,
            "errors": list(self.errors),
        }


# ===========================================================================
# 工具
# ===========================================================================
def _coerce_amount(value: Any, *, field_name: str = "金额") -> Decimal:
    """把入参转成 4 位小数的正数 Decimal。

    :raises AppException: 非数值 / 非正数（VALIDATION_ERROR，400）
    """
    try:
        amount = money(value)
    except Exception as exc:  # noqa: BLE001
        raise AppException(
            f"{field_name}格式不正确",
            code=ErrorCode.VALIDATION_ERROR,
            detail={"value": repr(value)},
        ) from exc

    if amount <= 0:
        raise AppException(
            f"{field_name}必须为正",
            code=ErrorCode.VALIDATION_ERROR,
            detail={"amount": float(amount)},
        )
    return amount


def should_write_due_at(amount: Any) -> bool:
    """该笔借款是否属于「大额」（需 1 小时内还清）。

    阈值与期限都取自 settings，不硬编码。
    """
    return money(amount) > money(settings.LOAN_DUE_THRESHOLD)


async def _write_audit(
    session: AsyncSession,
    *,
    user_id: int,
    action: str,
    detail: Optional[Mapping[str, Any]] = None,
    ip: Optional[str] = None,
) -> None:
    """写审计日志（设计文档 15.2）。

    ⚠️ 必须显式 flush：本项目的会话配置是 `autoflush=False`，
       SELECT 不会自动把待写对象刷进事务。不 flush 的话，
       同一个会话里紧接着 `select(AuditLog)` 会查不到刚写的审计记录
       （看起来像「审计没写」）。

    为什么不复用 CreatedAtMixin：audit_logs 的 created_at 需要索引，
    模型里已单独声明（见 models/audit.py）。
    """
    session.add(
        AuditLog(
            user_id=user_id,
            action=action,
            detail=dict(detail) if detail else None,
            ip=ip,
        )
    )
    await session.flush()


async def _safe_check_achievements(
    session: AsyncSession,
    user: User,
    event: str,
    data: Mapping[str, Any],
) -> List[UnlockedAchievement]:
    """调用成就判定（薄封装，保持本模块内调用点简短可读）。

    真正的“永不抛异常”保护在 achievement.safe_check_achievements 里，
    四个业务模块（trade / position / liquidation / loan）共用同一份实现，
    避免各写一份各自慢慢跑偏。
    """
    return await safe_check_achievements(session, user, event, data)


# ===========================================================================
# 借款
# ===========================================================================
async def borrow(
    session: AsyncSession,
    user: User,
    amount: Any,
    *,
    channel_id: Optional[int] = None,
    ip: Optional[str] = None,
    notify: bool = True,
) -> BorrowResult:
    """借款（设计文档 10.1）。

    :param channel_id: ⚠️ **只接受 None（Mode A）**。
        频道内不支持贷款（用户拍板规则 D1）—— 传非 None 直接报错。

    校验顺序（先便宜的、再贵的；错误信息尽量具体）：
      0) 频道域 → 直接拒（D1）
      1) 金额为正
      2) 金额 ≤ settings.LOAN_MAX（200000）
      3) 当前没有未还清的贷款（同一时刻最多一笔）
    然后：写 loans → 余额到账 → 写审计 → 成就判定。

    :param amount: 借款金额
    :param ip:     来源 IP（写审计用）
    :param notify: 是否推送成就解锁（测试 / 批处理可关）
    :return: BorrowResult
    :raises LoanNotAvailableInChannelError: channel_id 非 None（D1）
    :raises AppException:             金额非法
    :raises LoanLimitExceededError:   超过 200000
    :raises LoanAlreadyActiveError:   已有未结清贷款

    只 flush，不 commit（规则 T5）。

    ★★ 为什么把频道校验放在**函数内部的第一位**（而不是只写在 API 层）：
      与“断线冻结不再拦下单”同一类教训 —— **守卫写在调用点就会漏**。
      借款有三个入口（REST 接口、贷款任务、将来的批处理/脚本），
      只写在 API 层的话，从任务或脚本调进来就能在频道里借到大厅的钱。
      放在服务层，三个入口全部自动受保护（且不会报错、只是拒绝）。
    """
    if channel_id is not None:
        raise LoanNotAvailableInChannelError(channel_id=channel_id)

    wanted = _coerce_amount(amount, field_name="借款金额")
    limit = money(settings.LOAN_MAX)

    # ---- 2. 上限校验 ----
    if wanted > limit:
        raise LoanLimitExceededError(
            f"借款金额超出上限（最高 {limit}）",
            amount=float(wanted),
            limit=float(limit),
        )

    # ---- 3. 同时只能有一笔未还清 ----
    #
    # ★★ 【并发 2026-10-14】在这条**读库判断**之前先锁钱包行。
    #   为什么必须锁在前（而不是放在后面的“余额到账”处）：
    #   本函数保护的是一条**业务不变量** —— “同一时刻最多一笔未还清贷款”。
    #   它靠“查一下有没有”实现：两个标签页同时点借款时，两边都查到“没有”
    #   → 都放行 → **两笔贷款都建成了**（每笔都在 20 万上限内，单看都不算超）。
    #   扣款本身不会错（是入账），错的是这个判断。
    #   所以锁必须在**第一次读库之前**取得 —— 放在扣款处就等于没锁。
    #   （这一点我第一版写错过：注释写“保护未还贷款判断”、代码却放在扣款处。）
    from app.services.wallet import lock_wallet_row  # 延迟导入：避免与 position 循环

    await lock_wallet_row(session, user, channel_id)
    existing = await get_active_loan(session, user.id)
    if existing is not None:
        raise LoanAlreadyActiveError(
            "已有未结清的贷款，请先还清后再借",
            detail={
                "loan_id": existing.id,
                "remaining": float(existing.remaining),
                "interest": float(existing.interest),
            },
        )

    now = now_utc()

    # ---- 4. 大额借款写入期限（> 100000 → 1 小时内还清）----
    due_at: Optional[datetime] = None
    if should_write_due_at(wanted):
        due_at = now + timedelta(seconds=int(settings.LOAN_DUE_SECONDS))

    # ---- 5. 落库 ----
    loan = Loan(
        user_id=user.id,
        principal=wanted,
        remaining=wanted,
        interest=Decimal("0.0000"),
        # 显式写时间：不用 server_default，因为计息公式依赖它，且对象创建后要立刻可读
        borrowed_at=now,
        due_at=due_at,
        status=LoanStatus.ACTIVE,
    )
    session.add(loan)

    # ---- 6. 余额到账 ----
    # ★ 走钱包抽象层（本函数已保证 channel_id is None，即大厅钱包）——
    #   保留显式 channel_id=channel_id 而不直接写 user.balance，
    #   是为了让“借款只能落在大厅钱包”这件事在代码里看得见；
    #   将来若真要给频道加贷款，改的就是这一处（而它现在会拒）。
    #
    # ★★ 【并发 2026-10-14】本函数是**入账**（不会超扣）。
    #   锁已在第 3 步（“未还贷款”判断）之前取得 ——
    #   那里才是真正的竞态点（“同时最多一笔”是业务不变量，靠查库实现）。
    #   这里直接入账即可：add_balance 已是单条原子 UPDATE，不会丢更新。
    from app.services.wallet import add_balance  # 延迟导入：避免与 position 循环

    new_balance = await add_balance(session, user, wanted, channel_id=channel_id)

    await session.flush()  # 取到 loan.id

    # ---- 7. 审计 ----
    await _write_audit(
        session,
        user_id=user.id,
        action="borrow",
        detail={
            "loan_id": loan.id,
            "amount": float(wanted),
            "balance_after": float(new_balance),
            "due_at": due_at.isoformat() if due_at else None,
            "large": due_at is not None,
        },
        ip=ip,
    )

    # ---- 8. 成就判定（first_loan / loan_advanced / sorry_family）----
    unlocked = await _safe_check_achievements(
        session,
        user,
        EVENT_LOAN,
        {
            "amount": wanted,
            "balance": new_balance,
            "principal": wanted,
            "loan_id": loan.id,
        },
    )

    logger.info(
        "借款成功：user=%s loan=%s 金额=%s 余额=%s 期限=%s",
        user.id,
        loan.id,
        wanted,
        new_balance,
        due_at,
    )
    return BorrowResult(
        loan=loan,
        amount=wanted,
        balance_after=money(new_balance),
        due_at=due_at,
        unlocked=unlocked,
    )


# ===========================================================================
# 还款
# ===========================================================================
async def repay(
    session: AsyncSession,
    user: User,
    amount: Any,
    *,
    channel_id: Optional[int] = None,
    ip: Optional[str] = None,
    notify: bool = True,
) -> RepayResult:
    """还款（设计文档 10.3）。

    规则：
      · **先还本金，剩余还利息**
      · 本金（remaining）归零 → 利息冻结、status 置 repaid（见文件头语义选择 1）
      · 还款金额 > 总欠款 → LoanRepayExceededError
      · 余额不足 → InsufficientBalanceError

    :param channel_id: ⚠️ **只接受 None（Mode A）**。频道内既借不到也还不成（D1）：
      还款的钱只能来自**大厅钱包** —— 否则会出现“用频道里的钱去还大厅的债”，
      而这条资金通道正是 D3（两套钱包不可互转）明确禁止的。

    :return: RepayResult
    :raises LoanNotAvailableInChannelError: channel_id 非 None（D1）
    :raises LoanNotFoundError:       没有未结清贷款
    :raises AppException:            金额非法
    :raises LoanRepayExceededError:  还款超过总欠款
    :raises InsufficientBalanceError: 余额不够

    只 flush，不 commit（规则 T5）。
    """
    if channel_id is not None:
        raise LoanNotAvailableInChannelError(channel_id=channel_id)

    wanted = _coerce_amount(amount, field_name="还款金额")
    now = now_utc()

    # ★★ 【并发 2026-10-14】先锁钱包行，再读贷款。
    #   为什么必须在**读贷款**之前（而不只是扣款前）：
    #   下游的“先还本金后还利息”是根据 `loan.remaining / loan.interest` 算的。
    #   两个标签页同时还款时，两边都读到 remaining=1000，各自都减 1000 ——
    #   结果本金被减了两次（−1000），而钱只还了一笔。
    #   ⇒ 锁必须覆盖「读贷款 → 算分配 → 写贷款 → 扣款」这整段。
    from app.services.wallet import lock_wallet_row  # 延迟导入：避免与 position 循环

    await lock_wallet_row(session, user, channel_id)

    # ---- 1. 必须有未结清贷款 ----
    loan = await get_active_loan(session, user.id)
    if loan is None:
        raise LoanNotFoundError("当前没有未结清的贷款")

    # ---- 2. 先把利息更新到「此刻」，避免少收利息 ----
    #     （定时任务每 30 秒跑一次，两次之间这个值可能是旧的）
    loan.interest = calculate_interest(loan, now)

    total_debt = money(loan.remaining + loan.interest)

    # ---- 3. 还款金额校验 ----
    if wanted > total_debt:
        raise LoanRepayExceededError(
            f"还款金额 {wanted} 超过应还总额 {total_debt}",
            detail={"amount": float(wanted), "total_debt": float(total_debt)},
        )

    # ---- 4. 余额校验（还款的钱来自账户余额）----
    # ★ 走 wallet（channel_id 已保证为 None，即大厅钱包）；
    #   下面所有需要余额的地方都用 new_balance，不再读 user.balance。
    #
    # ★★ 【并发 2026-10-14】两道防护（与 trade.place_order 同一套）：
    #   · 行锁（已在函数开头取得）：让第二个请求等到第一个提交；
    #   · `deduct_balance`：把 `balance >= wanted` 写进 UPDATE 的 WHERE ——
    #     **不依赖行锁**，所以 SQLite（无行锁）上也成立。
    #   只靠读—判—扣的话，两个并发还款会各自读到同一份余额、都判“够”、
    #   都扣 → 余额被扣成负数。
    from app.services.wallet import deduct_balance, get_balance
    from app.services.wallet import InsufficientWalletBalanceError

    balance = await get_balance(session, user, channel_id)
    if balance < wanted:
        # 注意 InsufficientBalanceError 的关键字参数是 required / available
        # （定义在 core/exceptions.py），不要传 detail —— 它的 __init__ 不接受。
        raise InsufficientBalanceError(
            f"余额不足，当前余额 {balance}，需要 {wanted}",
            required=float(wanted),
            available=float(balance),
        )

    # ---- 5. 先本金、后利息 ----
    paid_principal = money(min(wanted, loan.remaining))
    leftover = money(wanted - paid_principal)
    paid_interest = money(min(leftover, loan.interest))

    accrued_interest_before = money(loan.interest)  # 用于成就判定（利息滚雪球）

    loan.remaining = money(loan.remaining - paid_principal)
    loan.interest = money(loan.interest - paid_interest)
    # ★★ 条件扣款（见第 4 步说明）：从“校验通过”到这里之间，
    #   钱可能已被一个并发请求用掉 —— 那样影响 0 行，必须**当场报错并整体回滚**，
    #   不能让“贷款已还、钱却不够”这种不一致落到库里。
    try:
        new_balance = await deduct_balance(session, user, wanted, channel_id=channel_id)
    except InsufficientWalletBalanceError as exc:
        available_now = (exc.detail or {}).get("available")
        raise InsufficientBalanceError(
            f"余额不足（并发扣款），当前余额 {available_now}，需要 {wanted}",
            required=float(wanted),
            available=float(available_now or 0),
        ) from exc

    # ---- 6. 本金归零 → 利息冻结 + 结清 ----
    is_cleared = loan.remaining <= 0
    interest_frozen = Decimal("0.0000")
    if is_cleared:
        # 「冻结」= 未付利息不再增长（也不再计入总欠款）。
        # 按用户明确的规则，本金归零即视为结清（status → repaid）。
        interest_frozen = money(loan.interest)
        loan.interest = Decimal("0.0000")
        loan.status = LoanStatus.REPAID
        loan.repaid_at = now
        if interest_frozen > 0:
            logger.info(
                "贷款 %s 本金已还清，冻结/免除未付利息 %s（规则：本金归零即结清）",
                loan.id,
                interest_frozen,
            )

    await session.flush()

    # ---- 7. 审计 ----
    await _write_audit(
        session,
        user_id=user.id,
        action="repay",
        detail={
            "loan_id": loan.id,
            "amount": float(wanted),
            "paid_principal": float(paid_principal),
            "paid_interest": float(paid_interest),
            "balance_after": float(new_balance),
            "is_cleared": is_cleared,
            "interest_frozen": float(interest_frozen),
            "remaining": float(loan.remaining),
        },
        ip=ip,
    )

    # ---- 8. 成就判定（one_hour_limit / interest_snowball）----
    repay_seconds = (now - loan.borrowed_at).total_seconds()
    unlocked = await _safe_check_achievements(
        session,
        user,
        EVENT_REPAY,
        {
            "amount": wanted,
            "paid_principal": paid_principal,
            "paid_interest": paid_interest,
            "balance": new_balance,
            "principal": loan.principal,
            # 用「还款前」的累计利息判定「利息超过本金」——
            # 滚雪球是在欠着的时候发生的，还完之后再比就没有意义了
            "interest": accrued_interest_before,
            "repay_seconds": repay_seconds,
            "is_cleared": is_cleared,
            "loan_id": loan.id,
        },
    )

    logger.info(
        "还款成功：user=%s loan=%s 还款=%s（本金 %s / 利息 %s）余额=%s 已结清=%s",
        user.id,
        loan.id,
        wanted,
        paid_principal,
        paid_interest,
        new_balance,
        is_cleared,
    )
    return RepayResult(
        loan=loan,
        amount=wanted,
        paid_principal=paid_principal,
        paid_interest=paid_interest,
        balance_after=money(new_balance),
        is_cleared=is_cleared,
        interest_frozen=interest_frozen,
        unlocked=unlocked,
    )


# ===========================================================================
# 逾期检查
# ===========================================================================
async def _mark_loan_handled(loan: Loan, now: datetime) -> None:
    """把「已逾期并已强平处理」的贷款标记为已处理（幂等保护）。

    ★ 为什么需要这一步（实现中发现的真实问题）：
      逾期强平会走 finalize_liquidation → handle_after_liquidation，
      若玩家资不抵债就会**写一条上天台记录**。
      而逾期扫描是**周期性**的（每小时一次）：如果每次扫描都重新处理同一笔逾期贷款，
      就会反复写上天台记录 —— 玩家会莫名多出「上天台 N 次」的历史，
      连带把「上天台（进阶）」这类按次数判定的成就刷出来。
      因此处理完把 due_at 置空，表示「这笔贷款的逾期后果已经执行过了」。

    注意：这是**实现层的幂等保护**，不改变业务规则 ——
    贷款状态仍是 active（玩家仍需还钱），只是不再重复触发强平与天台记录。
    """
    loan.due_at = None
    logger.warning(
        "贷款 %s（user=%s）逾期已处理：清空 due_at 以避免重复强平（逾期强平每笔只执行一次）",
        loan.id,
        loan.user_id,
    )


async def check_overdue(
    session: AsyncSession,
    now: Optional[datetime] = None,
    *,
    notify: bool = True,
) -> OverdueResult:
    """逾期检查（设计文档 10.4）。

    对每笔 `status=active` 且 `due_at ≤ now` 的贷款：
      1) 强制平仓全部持仓（liquidation.force_liquidate_for_loan）
      2) 平仓后仍资不抵债 → 由 finalize_liquidation 判定并写上天台记录
      3) 标记该贷款「已处理」，避免下轮扫描重复执行

    单笔失败不影响其他笔（收集到 errors），与定时任务的容错风格一致。

    :return: OverdueResult
    """
    moment = now_utc() if now is None else now
    result = OverdueResult()

    stmt = select(Loan).where(
        Loan.status == LoanStatus.ACTIVE,
        Loan.due_at.is_not(None),
        Loan.due_at <= moment,
    )
    loans: List[Loan] = list((await session.execute(stmt)).scalars().all())
    result.checked = len(loans)

    if not loans:
        return result

    # 惰性导入：liquidation 会 import trade → position → achievement，
    # 而本模块被 api/tasks 导入；放在函数内可避免加载期的依赖缠绕。
    from app.services.liquidation import force_liquidate_for_loan

    for loan in loans:
        user = await session.get(User, loan.user_id)
        if user is None:
            # 用户已被删除（外键 CASCADE 正常不会出现）——跳过并留下痕迹
            result.errors.append(f"loan {loan.id}: user {loan.user_id} 不存在")
            logger.error("逾期贷款 %s 的用户 %s 不存在，已跳过", loan.id, loan.user_id)
            continue

        due_at_before = loan.due_at
        try:
            liquidation = await force_liquidate_for_loan(session, user)
        except Exception as exc:  # noqa: BLE001 - 单笔失败不影响其他用户
            result.errors.append(f"loan {loan.id}: {type(exc).__name__}: {exc}")
            logger.error("贷款逾期强平失败 loan=%s user=%s: %s", loan.id, loan.user_id, exc)
            continue

        # 逾期强平后判定「去向」可能命中天台类成就。
        # 这里补一次事件判定：虽然 liquidation 模块自身也会挂钩，
        # 但那条路径只覆盖 finalize_liquidation 内部；逾期这条路径同样需要走一遍，
        # 否则「逾期导致的爆仓」会漏掉部分成就。
        # ★ 余额通过 wallet 读取（Mode A：channel_id=None）——
        #   本路径只会处理**大厅贷款**，所以显式传 None，
        #   而不是靠“读 user.balance 也是对的”这个巧合。
        #   ⚠️ 必须放在 `if notify` **外面**：下面的 OverdueItem 也要用它；
        #      放进去的话 notify=False 时这一行未定义 → NameError（写时就踩过一次）。
        from app.services.wallet import get_balance

        debt_balance = await get_balance(session, user, None)

        if notify:
            await _safe_check_achievements(
                session,
                user,
                EVENT_LIQUIDATION,
                {
                    "pnl": liquidation.total_pnl,
                    "balance": debt_balance,
                    "reason": "loan_overdue",
                },
            )

        action_code = liquidation.action.code if liquidation.action else None
        rooftop_id = liquidation.rooftop.id if liquidation.rooftop else None

        await _mark_loan_handled(loan, moment)

        item = OverdueItem(
            user_id=user.id,
            loan_id=loan.id,
            closed_count=len(liquidation.closed),
            balance_after=money(debt_balance),
            action_code=action_code,
            rooftop_id=rooftop_id,
            due_at=due_at_before,
        )
        result.handled.append(item)

        logger.warning(
            "贷款逾期强平：user=%s loan=%s 逾期于 %s，平仓 %d 笔，余额 %s，去向 %s",
            user.id,
            loan.id,
            due_at_before,
            item.closed_count,
            item.balance_after,
            action_code,
        )

    await session.flush()
    return result


# ===========================================================================
# 状态查询
# ===========================================================================
async def get_loan_status(
    session: AsyncSession,
    user: User,
    *,
    channel_id: Optional[int] = None,
) -> LoanStatusInfo:
    """查询当前贷款状态（纯读取，设计文档 10.5）。

    利息用「当前时间」重算：定时任务每 30 秒跑一次，两次之间查询到的
    loan.interest 可能是旧值；重算一次才能保证玩家看到的永远是此刻真实应付金额。

    :param channel_id: ⚠️ **只接受 None（Mode A）**。
        频道内不支持贷款（D1），因此也没有“贷款状态”可查 ——
        传非 None 直接拒，而不是返回一个 has_loan=False 的空状态。
        ★ 这一点很重要：空状态在界面上看起来与「还没借过款」
          完全一样，于是前端会正常显示借款按钮 —— 而那个按钮背后是禁止的。
          报错才能让“频道里没有贷款这回事”变成一件看得见的事。

    :raises LoanNotAvailableInChannelError: channel_id 非 None（D1）
    """
    if channel_id is not None:
        raise LoanNotAvailableInChannelError(channel_id=channel_id)

    loan = await get_active_loan(session, user.id)
    now = now_utc()

    if loan is None:
        return LoanStatusInfo(
            has_loan=False,
            loan=None,
            accrued_interest=Decimal("0.0000"),
            total_debt=Decimal("0.0000"),
            due_at=None,
            is_overdue=False,
            seconds_left=None,
        )

    accrued = calculate_interest(loan, now)

    seconds_left: Optional[int] = None
    if loan.due_at is not None:
        # due_at 与 now 都是 naive UTC，相减安全（避免 aware/naive 混用报错）
        seconds_left = int((loan.due_at - now).total_seconds())

    return LoanStatusInfo(
        has_loan=True,
        loan=loan,
        accrued_interest=accrued,
        total_debt=money(loan.remaining + accrued),
        due_at=loan.due_at,
        is_overdue=loan.is_overdue(now),
        seconds_left=seconds_left,
    )

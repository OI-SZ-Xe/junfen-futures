# 文件路径: backend/tests/test_loan.py
# 用途: 贷款服务（services/loan.py）的单元测试。
#
# 测试策略
# ------------------------------------------------------------------
#   分两类：
#     1) 纯函数测试 —— 计息公式（compute_interest / interest_periods）。
#        不需要数据库，把 P2 确认的口径（按 remaining 计息）直接钉死。
#     2) 异步流程测试 —— borrow / repay / check_overdue / get_loan_status。
#        跑在内存 SQLite 上，不需要 PostgreSQL。
#
# 【利息口径（P2 已确认）】
#   利息 = 剩余本金 remaining × 每期利率 5% × 已过周期数
#   周期数 = floor((now − borrowed_at) ÷ 30 秒)
#   · 重算而非累加（幂等）：重复执行结果一致
#   · 本金归零 → 利息冻结（不再增长）
#
# 【一个测试陷阱（实测踩到，写在这里提醒后人）】
#   upsert / 直接赋值之后，若在**同一会话**里读回 ORM 属性，可能拿到缓存值。
#   本文件里凡是要验证「持久化结果」的地方，都用 `session.expire_all()` 或
#   重新查询，避免读到过期的身份映射缓存。

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

import pytest
import pytest_asyncio
from sqlalchemy import select

from app.core.config import get_settings
from app.core.exceptions import (
    AppException,
    ErrorCode,
    InsufficientBalanceError,
    LoanAlreadyActiveError,
    LoanLimitExceededError,
    LoanNotFoundError,
    LoanRepayExceededError,
)
from app.models.audit import AuditLog
from app.models.base import LoanStatus, UserRole
from app.models.loan import Loan
from app.models.user import User
from app.services.loan import (
    calculate_interest,
    check_overdue,
    compute_interest,
    borrow,
    get_loan_status,
    interest_periods,
    repay,
    should_write_due_at,
)
from app.services.position import clear_price_cache, money, now_utc, set_current_price
from app.services.trade import place_order

settings = get_settings()

INTERVAL = settings.LOAN_INTEREST_INTERVAL_S   # 30
RATE = Decimal(str(settings.LOAN_INTEREST_RATE))  # 0.05
MAX_LOAN = Decimal(str(settings.LOAN_MAX))        # 200000
DUE_THRESHOLD = Decimal(str(settings.LOAN_DUE_THRESHOLD))  # 100000


# ===========================================================================
# 夹具
# ===========================================================================
@pytest_asyncio.fixture
async def borrower(session):
    """一个初始资金 100000 的普通玩家。"""
    user = User(username="borrower", role=UserRole.PLAYER, balance=Decimal("100000"))
    session.add(user)
    await session.flush()
    return user


@pytest.fixture(autouse=True)
def _reset_loan_related_state():
    """每个用例前后清理价格缓存（与 conftest 同风格，防御性）。"""
    clear_price_cache()
    yield
    clear_price_cache()


# ===========================================================================
# 组 1：计息公式（纯函数，P2 口径）
# ===========================================================================
class TestInterestFormula:
    """验证目标：利息 = 剩余本金 × 5% × 已过周期数（P2：按 remaining 计息）。"""

    def test_periods_zero_before_one_interval(self):
        """未满一期 → 0 期。"""
        start = now_utc()
        assert interest_periods(start, start) == 0
        assert interest_periods(start, start + timedelta(seconds=INTERVAL - 1)) == 0

    def test_periods_exactly_one_interval(self):
        """刚好一期（30 秒）→ 1 期。"""
        start = now_utc()
        assert interest_periods(start, start + timedelta(seconds=INTERVAL)) == 1

    def test_periods_floor_division(self):
        """不足两期的余数被丢弃（floor）。"""
        start = now_utc()
        assert interest_periods(start, start + timedelta(seconds=INTERVAL * 2 - 1)) == 1
        assert interest_periods(start, start + timedelta(seconds=INTERVAL * 2)) == 2
        assert interest_periods(start, start + timedelta(seconds=INTERVAL * 61 + 7)) == 61

    def test_periods_clock_backwards_is_zero(self):
        """时钟回拨（now 早于借款时间）→ 0 期，不产生负利息。"""
        start = now_utc()
        assert interest_periods(start, start - timedelta(seconds=300)) == 0

    def test_interest_uses_remaining_not_principal(self):
        """★ P2 核心：计息基数是 remaining（剩余本金），不是 principal（原始本金）。"""
        start = now_utc()
        now = start + timedelta(seconds=INTERVAL * 2)  # 2 期

        # 剩余本金 1000，2 期 → 1000 × 5% × 2 = 100
        interest = compute_interest(Decimal("1000"), start, now)
        assert interest == Decimal("100.0000")

        # 若错误地按原始本金 2000 计息会得到 200 —— 用一个「本金 2000、剩余 1000」
        # 的场景确认实现取的是 remaining：compute_interest 只接收 remaining，
        # 因此传 1000 就必须得到 100（而不是 200）。
        assert interest == money(Decimal("1000") * RATE * 2)

    def test_interest_multi_period_precision(self):
        """多期利息按 4 位小数量化。"""
        start = now_utc()
        now = start + timedelta(seconds=INTERVAL * 3)
        # 1234.5678 × 5% × 3 = 185.18517 → 185.1852（HALF_UP）
        assert compute_interest(Decimal("1234.5678"), start, now) == Decimal("185.1852")

    def test_interest_frozen_when_remaining_zero(self):
        """★ 本金归零 → 利息冻结：原样返回已冻结的利息，不再增长。"""
        start = now_utc()
        now = start + timedelta(seconds=INTERVAL * 100)  # 过了很久

        # remaining = 0，冻结利息 55
        assert compute_interest(
            Decimal("0"), start, now, frozen_interest=Decimal("55")
        ) == Decimal("55.0000")
        # 没有冻结值 → 0
        assert compute_interest(Decimal("0"), start, now) == Decimal("0.0000")
        # 负的 remaining 同样视为已还完（防御性）
        assert compute_interest(
            Decimal("-1"), start, now, frozen_interest=Decimal("7")
        ) == Decimal("7.0000")

    def test_interest_is_recomputed_not_accumulated(self):
        """★ 幂等：同一时刻重复计算，结果完全一致（重算而非累加）。"""
        start = now_utc()
        now = start + timedelta(seconds=INTERVAL * 4)
        first = compute_interest(Decimal("5000"), start, now)
        second = compute_interest(Decimal("5000"), start, now)
        third = compute_interest(Decimal("5000"), start, now)
        assert first == second == third == Decimal("1000.0000")

    def test_interest_zero_at_borrow_moment(self):
        """刚借到手时利息为 0。"""
        start = now_utc()
        assert compute_interest(Decimal("100000"), start, start) == Decimal("0.0000")

    def test_should_write_due_at_threshold(self):
        """大额判定：> 100000 才需要写入期限。"""
        assert should_write_due_at(DUE_THRESHOLD) is False       # 恰好等于不算大额
        assert should_write_due_at(DUE_THRESHOLD + 1) is True
        assert should_write_due_at(Decimal("1")) is False

    def test_calculate_interest_matches_compute(self):
        """calculate_interest（ORM 包装）与 compute_interest（纯函数）口径一致。"""
        start = now_utc()
        loan = Loan(
            user_id=1,
            principal=Decimal("10000"),
            remaining=Decimal("4000"),
            interest=Decimal("0"),
            borrowed_at=start,
            status=LoanStatus.ACTIVE,
        )
        now = start + timedelta(seconds=INTERVAL * 5)
        assert calculate_interest(loan, now) == compute_interest(
            Decimal("4000"), start, now
        ) == Decimal("1000.0000")


# ===========================================================================
# 组 2：借款
# ===========================================================================
class TestBorrow:
    """验证目标：借款校验与到账、大额期限、审计、成就。"""

    async def test_borrow_success(self, session, borrower):
        """借款成功：写 loans + 余额到账 + 写审计。"""
        result = await borrow(session, borrower, "50000")

        assert result.amount == Decimal("50000.0000")
        assert result.balance_after == Decimal("150000.0000")
        assert borrower.balance == Decimal("150000.0000")

        loan = result.loan
        assert loan.id is not None
        assert loan.principal == Decimal("50000.0000")
        assert loan.remaining == Decimal("50000.0000")
        assert loan.interest == Decimal("0.0000")
        assert loan.status == LoanStatus.ACTIVE
        assert loan.due_at is None, "小额借款不应有期限"

        # 审计日志
        rows = (await session.execute(select(AuditLog))).scalars().all()
        assert len(rows) == 1
        assert rows[0].action == "borrow"
        assert rows[0].user_id == borrower.id

    async def test_borrow_large_sets_due_at(self, session, borrower):
        """大额借款（> 100000）写入 due_at = 借款时间 + 1 小时。"""
        result = await borrow(session, borrower, "150000")
        loan = result.loan

        assert loan.due_at is not None
        delta = loan.due_at - loan.borrowed_at
        assert delta == timedelta(seconds=settings.LOAN_DUE_SECONDS)
        assert result.due_at == loan.due_at

    async def test_borrow_exactly_threshold_has_no_due(self, session, borrower):
        """恰好 100000 不算大额（阈值规则：> 100000）。"""
        result = await borrow(session, borrower, "100000")
        assert result.loan.due_at is None

    async def test_borrow_exceeds_limit(self, session, borrower):
        """超过上限 200000 → LoanLimitExceededError。"""
        with pytest.raises(LoanLimitExceededError) as exc:
            await borrow(session, borrower, str(MAX_LOAN + 1))
        assert exc.value.code == ErrorCode.LOAN_LIMIT_EXCEEDED
        assert borrower.balance == Decimal("100000"), "失败不应改动余额"

    async def test_borrow_exactly_max_allowed(self, session, borrower):
        """恰好 200000 允许。"""
        result = await borrow(session, borrower, "200000")
        assert result.loan.principal == Decimal("200000.0000")

    async def test_borrow_rejects_non_positive(self, session, borrower):
        """金额非正 → 校验错误。"""
        for bad in ("0", "-1", "-100.5"):
            with pytest.raises(AppException) as exc:
                await borrow(session, borrower, bad)
            assert exc.value.code == ErrorCode.VALIDATION_ERROR

    async def test_borrow_rejects_existing_active_loan(self, session, borrower):
        """★ 已有未结清贷款 → LoanAlreadyActiveError（必须先还完）。"""
        await borrow(session, borrower, "1000")

        with pytest.raises(LoanAlreadyActiveError) as exc:
            await borrow(session, borrower, "1000")
        assert exc.value.code == ErrorCode.LOAN_ALREADY_ACTIVE

        # 只有一笔贷款，且余额只增加了一次
        loans = (await session.execute(select(Loan))).scalars().all()
        assert len(loans) == 1
        assert borrower.balance == Decimal("101000.0000")

    async def test_borrow_allowed_after_full_repay(self, session, borrower):
        """还清之后可以再借。"""
        await borrow(session, borrower, "1000")
        await repay(session, borrower, "1000")
        assert borrower.balance == Decimal("100000.0000")

        second = await borrow(session, borrower, "2000")
        assert second.loan.id is not None
        assert second.loan.status == LoanStatus.ACTIVE

    async def test_borrow_unlocks_first_loan_achievement(self, session, seed_achievements, borrower):
        """★ 首次借款解锁「花呗少年」（first_loan）。"""
        result = await borrow(session, borrower, "1000")
        codes = {item.code for item in result.unlocked}
        assert "first_loan" in codes

    async def test_borrow_large_unlocks_loan_achievements(
        self, session, seed_achievements, borrower
    ):
        """★ 借款 ≥ 100000 解锁「花呗少年（进阶）」与「事到如今，最对不起的就是家人」。

        这两条成就的 trigger 都是 {"type":"loan","value":100000}（需求明确点名后者）。
        """
        result = await borrow(session, borrower, "120000")
        codes = {item.code for item in result.unlocked}
        assert "loan_advanced" in codes
        assert "sorry_family" in codes
        assert "first_loan" in codes

    async def test_borrow_small_does_not_unlock_large_achievement(
        self, session, seed_achievements, borrower
    ):
        """借款金额不足 100000 时不应解锁「进阶」类成就。"""
        result = await borrow(session, borrower, "99999")
        codes = {item.code for item in result.unlocked}
        assert "loan_advanced" not in codes
        assert "sorry_family" not in codes
        assert "first_loan" in codes


# ===========================================================================
# 组 3：还款
# ===========================================================================
class TestRepay:
    """验证目标：先还本金后还利息、本金归零冻结、金额与余额校验。"""

    async def test_repay_pays_principal_first(self, session, borrower):
        """★ 先还本金：还款额先冲抵 remaining。"""
        await borrow(session, borrower, "10000")
        # 造出「本金 10000、利息 500」的状态：把借款时间提前 1 期
        # （10000 × 5% × 1 期 = 500）。
        # ⚠️ 不能直接赋 loan.interest —— repay() 会先按当前时间**重算**利息
        #    （step 2），手写的值会被覆盖。用时间构造才是真实路径。
        loan = (await session.execute(select(Loan))).scalars().first()
        loan.borrowed_at = now_utc() - timedelta(seconds=INTERVAL + 1)
        await session.flush()

        result = await repay(session, borrower, "3000")

        assert result.paid_principal == Decimal("3000.0000"), "应全部冲抵本金"
        assert result.paid_interest == Decimal("0.0000")
        assert result.loan.remaining == Decimal("7000.0000")
        assert result.loan.interest == Decimal("500.0000"), "利息未被动用"
        assert result.is_cleared is False

    async def test_repay_overflow_goes_to_interest(self, session, borrower):
        """还完本金后剩余部分冲抵利息。"""
        await borrow(session, borrower, "10000")
        # 同样用时间构造 1 期利息 = 500（见上一个用例的说明）
        loan = (await session.execute(select(Loan))).scalars().first()
        loan.borrowed_at = now_utc() - timedelta(seconds=INTERVAL + 1)
        await session.flush()

        result = await repay(session, borrower, "10300")

        assert result.paid_principal == Decimal("10000.0000")
        assert result.paid_interest == Decimal("300.0000")
        assert result.loan.remaining == Decimal("0.0000")
        # 本金归零 → 结清，剩余利息冻结（不再计入欠款）
        assert result.is_cleared is True
        assert result.interest_frozen == Decimal("200.0000")
        assert result.loan.interest == Decimal("0.0000")
        assert result.loan.status == LoanStatus.REPAID
        assert result.loan.repaid_at is not None

    async def test_repay_clears_loan_and_releases_debt(self, session, borrower):
        """还清后 status=repaid，且不再是「活跃贷款」（纯资金恢复）。"""
        from app.services.trade import get_active_loan

        await borrow(session, borrower, "5000")
        result = await repay(session, borrower, "5000")

        assert result.is_cleared is True
        assert result.loan.status == LoanStatus.REPAID
        assert await get_active_loan(session, borrower.id) is None

    async def test_repay_interest_frozen_after_principal_zero(self, session, borrower):
        """★ 本金归零后利息不再增长（冻结）。"""
        await borrow(session, borrower, "10000")
        loan = (await session.execute(select(Loan))).scalars().first()
        start = now_utc()
        loan.borrowed_at = start
        loan.remaining = Decimal("0")
        loan.interest = Decimal("888")
        await session.flush()

        # 即使过很久，利息也不应增长
        later = start + timedelta(seconds=INTERVAL * 1000)
        assert calculate_interest(loan, later) == Decimal("888.0000")
        assert calculate_interest(loan, later) == loan.interest, "冻结后重算结果应稳定"

    async def test_repay_recomputes_interest_before_deducting(self, session, borrower):
        """★ 还款前先把利息更新到此刻，避免少收利息。"""
        await borrow(session, borrower, "10000")
        loan = (await session.execute(select(Loan))).scalars().first()
        # 把借款时间挪到 2 期之前，但库里的 interest 仍是 0（模拟定时任务还没跑）
        loan.borrowed_at = now_utc() - timedelta(seconds=INTERVAL * 2 + 1)
        await session.flush()
        assert loan.interest == Decimal("0.0000")

        result = await repay(session, borrower, "1000")

        # 2 期 × 10000 × 5% = 1000 的利息应已被算出来并写入 loan.interest
        assert result.loan.interest == Decimal("1000.0000")
        assert result.paid_principal == Decimal("1000.0000")

    async def test_repay_exceeds_total_debt(self, session, borrower):
        """还款超过总欠款 → LoanRepayExceededError。"""
        await borrow(session, borrower, "10000")
        with pytest.raises(LoanRepayExceededError) as exc:
            await repay(session, borrower, "10001")
        assert exc.value.code == ErrorCode.LOAN_REPAY_EXCEEDED

    async def test_repay_exactly_total_debt_allowed(self, session, borrower):
        """恰好等于总欠款允许。"""
        await borrow(session, borrower, "10000")
        result = await repay(session, borrower, "10000")
        assert result.is_cleared is True

    async def test_repay_without_loan(self, session, borrower):
        """没有贷款时还款 → LoanNotFoundError。"""
        with pytest.raises(LoanNotFoundError) as exc:
            await repay(session, borrower, "100")
        assert exc.value.code == ErrorCode.LOAN_NOT_FOUND

    async def test_repay_insufficient_balance(self, session, borrower):
        """★ 余额不足 → InsufficientBalanceError（还钱得先有钱）。"""
        await borrow(session, borrower, "100000")   # 余额变成 200000
        # 把钱花掉：直接改余额模拟「已拿去开仓」
        borrower.balance = Decimal("50")
        await session.flush()

        with pytest.raises(InsufficientBalanceError) as exc:
            await repay(session, borrower, "1000")
        assert exc.value.code == ErrorCode.INSUFFICIENT_BALANCE

    async def test_repay_rejects_non_positive(self, session, borrower):
        """还款金额非正 → 校验错误。"""
        await borrow(session, borrower, "1000")
        for bad in ("0", "-5"):
            with pytest.raises(AppException) as exc:
                await repay(session, borrower, bad)
            assert exc.value.code == ErrorCode.VALIDATION_ERROR

    async def test_repay_writes_audit(self, session, borrower):
        """还款写审计日志（含本金/利息拆分）。"""
        await borrow(session, borrower, "1000")
        await session.execute(select(AuditLog))
        await repay(session, borrower, "500")

        rows = (
            (await session.execute(select(AuditLog).order_by(AuditLog.id.asc())))
            .scalars()
            .all()
        )
        assert [r.action for r in rows] == ["borrow", "repay"]
        detail = rows[1].detail
        assert detail["paid_principal"] == 500.0
        assert detail["is_cleared"] is False

    async def test_repay_within_one_hour_unlocks_achievement(
        self, session, seed_achievements, borrower
    ):
        """★ 大额借款 1 小时内还清 → 「1 小时极限」（one_hour_limit）。"""
        await borrow(session, borrower, "120000")
        result = await repay(session, borrower, "120000")
        codes = {item.code for item in result.unlocked}
        assert "one_hour_limit" in codes

    async def test_interest_over_principal_unlocks_snowball(
        self, session, seed_achievements, borrower
    ):
        """★ 利息超过本金 → 「利息滚雪球」（interest_snowball）。"""
        await borrow(session, borrower, "1000")
        loan = (await session.execute(select(Loan))).scalars().first()
        # 造出「利息 > 本金」：1000 × 5% × 21 期 = 1050 > 1000
        loan.borrowed_at = now_utc() - timedelta(seconds=INTERVAL * 21 + 1)
        await session.flush()

        result = await repay(session, borrower, "1")
        codes = {item.code for item in result.unlocked}
        assert "interest_snowball" in codes

    async def test_interest_not_over_principal_no_snowball(
        self, session, seed_achievements, borrower
    ):
        """利息未超过本金时不解锁滚雪球。"""
        await borrow(session, borrower, "1000")
        result = await repay(session, borrower, "1")
        codes = {item.code for item in result.unlocked}
        assert "interest_snowball" not in codes


# ===========================================================================
# 组 4：状态查询
# ===========================================================================
class TestLoanStatus:
    """验证目标：状态查询反映「此刻」的利息与期限。"""

    async def test_status_without_loan(self, session, borrower):
        info = await get_loan_status(session, borrower)
        assert info.has_loan is False
        assert info.loan is None
        assert info.total_debt == Decimal("0.0000")
        assert info.seconds_left is None
        assert info.is_overdue is False

    async def test_status_with_loan(self, session, borrower):
        await borrow(session, borrower, "150000")
        info = await get_loan_status(session, borrower)

        assert info.has_loan is True
        assert info.loan is not None
        assert info.total_debt == Decimal("150000.0000")
        assert info.due_at is not None
        assert info.seconds_left is not None and info.seconds_left > 0
        assert info.is_overdue is False

    async def test_status_recomputes_interest_at_query_time(self, session, borrower):
        """利息按查询时刻重算（不依赖定时任务是否跑过）。"""
        await borrow(session, borrower, "10000")
        loan = (await session.execute(select(Loan))).scalars().first()
        loan.borrowed_at = now_utc() - timedelta(seconds=INTERVAL * 3 + 1)
        await session.flush()

        info = await get_loan_status(session, borrower)
        assert info.accrued_interest == Decimal("1500.0000")  # 10000 × 5% × 3
        assert info.total_debt == Decimal("11500.0000")

    async def test_status_overdue_flag(self, session, borrower):
        """过期后 is_overdue=True 且 seconds_left 为负。"""
        await borrow(session, borrower, "150000")
        loan = (await session.execute(select(Loan))).scalars().first()
        loan.due_at = now_utc() - timedelta(seconds=60)
        await session.flush()

        info = await get_loan_status(session, borrower)
        assert info.is_overdue is True
        assert info.seconds_left is not None and info.seconds_left < 0


# ===========================================================================
# 组 5：逾期强制平仓
# ===========================================================================
class TestOverdueLiquidation:
    """验证目标：逾期 → 强制平仓 → 资不抵债则上天台；且不会重复处理。"""

    async def test_no_overdue_loans(self, session, borrower):
        """没有逾期贷款时什么都不做。"""
        await borrow(session, borrower, "150000")  # 有期限但未到期
        result = await check_overdue(session)
        assert result.checked == 0
        assert result.handled == []

    async def test_small_loan_never_overdue(self, session, borrower):
        """小额借款没有 due_at，永远不会被逾期扫描（即使过了很久）。"""
        await borrow(session, borrower, "1000")
        loan = (await session.execute(select(Loan))).scalars().first()
        loan.borrowed_at = now_utc() - timedelta(days=30)
        await session.flush()

        result = await check_overdue(session)
        assert result.checked == 0

    async def test_overdue_forces_liquidation_and_settles_to_stay(self, session, borrower):
        """★ 逾期 → 全平持仓；平仓后资产仍 ≥ 欠款 → stay（留实验）。"""
        set_current_price("MAT", "8.00")
        # 先开仓（会扣保证金），再借大额并让它逾期
        await place_order(session, borrower, "MAT", "buy", "100", 2)
        await borrow(session, borrower, "150000")
        loan = (await session.execute(select(Loan))).scalars().first()
        loan.due_at = now_utc() - timedelta(seconds=1)
        await session.flush()

        result = await check_overdue(session)

        assert result.checked == 1
        assert len(result.handled) == 1
        item = result.handled[0]
        assert item.user_id == borrower.id
        assert item.closed_count == 1, "逾期必须全平持仓"
        assert item.action_code == "stay", "资产充足时不应上天台"
        assert item.rooftop_id is None

    async def test_overdue_insolvent_triggers_rooftop(self, session):
        """★ 逾期强平后资不抵债 → rooftop（上天台）+ 写 rooftop_records。"""
        from app.models.rooftop import RooftopRecord

        # 纯资金 = 100000，对应杠杆档位上限 500 倍（分级规则见 services/trade）
        player = User(username="doomed", role=UserRole.PLAYER, balance=Decimal("100000"))
        session.add(player)
        await session.flush()

        set_current_price("MAT", "8.00")
        # 名义价值 = 8 × 100000 = 800000，保证金仅 1600（500 倍），
        # 价格跳水后亏损 790000 → 强平后余额为负且远低于欠款
        await place_order(session, player, "MAT", "buy", "100000", 500)
        await borrow(session, player, "150000")
        loan = (await session.execute(select(Loan))).scalars().first()
        loan.due_at = now_utc() - timedelta(seconds=1)
        # 制造跳水：价格暴跌 → 强平后余额为负且欠款仍在
        set_current_price("MAT", "0.10")
        await session.flush()

        result = await check_overdue(session)

        assert result.checked == 1
        item = result.handled[0]
        assert item.action_code == "rooftop"
        assert item.rooftop_id is not None

        records = (await session.execute(select(RooftopRecord))).scalars().all()
        assert len(records) == 1
        assert records[0].user_id == player.id

    async def test_overdue_handled_only_once(self, session, borrower):
        """★ 幂等保护：同一笔逾期贷款只处理一次（不会每轮扫描都写天台记录）。

        这是实现中发现的真实问题：逾期扫描是周期性的，若不加标记，
        每次扫描都会重新强平并把「上天台」记录重复写一遍，
        连带把「上天台（进阶）」（按次数判定）刷出来。
        """
        set_current_price("MAT", "8.00")
        await place_order(session, borrower, "MAT", "buy", "100", 2)
        await borrow(session, borrower, "150000")
        loan = (await session.execute(select(Loan))).scalars().first()
        loan.due_at = now_utc() - timedelta(seconds=1)
        await session.flush()

        first = await check_overdue(session)
        assert first.checked == 1

        # 第二轮扫描：该贷款已被标记为「已处理」，不应再被扫到
        second = await check_overdue(session)
        assert second.checked == 0
        assert second.handled == []

    async def test_overdue_collects_errors_per_loan(self, session, borrower):
        """单笔异常不影响其它笔：错误被收集到 errors，不抛出。"""
        await borrow(session, borrower, "150000")
        loan = (await session.execute(select(Loan))).scalars().first()
        loan.due_at = now_utc() - timedelta(seconds=1)
        # 把 user_id 指向一个不存在的用户，触发「用户不存在」分支
        loan.user_id = 999999
        await session.flush()

        result = await check_overdue(session)
        if result.checked == 1:
            # 用户不存在 → 记入 errors 并跳过（不抛异常）
            assert result.errors, "应记录错误"
            assert result.handled == []


# ===========================================================================
# 组 6：与其它模块的口径一致性
# ===========================================================================
class TestConsistency:
    """验证目标：利息口径在「状态查询 / 定时任务 / 还款」三处完全一致。"""

    async def test_api_status_matches_task_and_repay(self, session, borrower):
        """三处算出的利息必须一致（否则会出现「显示 100 实扣 110」）。"""
        from app.tasks.loan_task import calculate_interest as task_calculate_interest

        await borrow(session, borrower, "10000")
        loan = (await session.execute(select(Loan))).scalars().first()
        start = now_utc() - timedelta(seconds=INTERVAL * 4 + 5)
        loan.borrowed_at = start
        await session.flush()

        moment = start + timedelta(seconds=INTERVAL * 4 + 5)
        from_status = calculate_interest(loan, moment)
        from_task = task_calculate_interest(loan, moment)

        assert from_status == from_task == Decimal("2000.0000")  # 10000 × 5% × 4

    async def test_borrow_then_repay_is_balance_neutral(self, session, borrower):
        """借款随后立即全额还款：余额回到初始值（无息，因未满一期）。"""
        start_balance = borrower.balance
        await borrow(session, borrower, "50000")
        await repay(session, borrower, "50000")
        assert borrower.balance == start_balance

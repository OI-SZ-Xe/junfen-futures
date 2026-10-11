# 文件路径: backend/app/services/account.py
# 用途: 账号重置（设计文档 9.3 reset_account）—— 「重新开始」。#
# 本文件为什么存在
# ------------------------------------------------------------------
#   `services/liquidation.py` 的注释里写着：
#     「事后余额会被重置（设计文档 9.3 reset_account）」
#   `users.reset_count` 列也早就建好了（注释：「账号重置次数（供成就系统统计）」），
#   成就系统里还有 `reset`（卸载又装，count=5）与三条 `reset_3_*` 判定，
#   并且 achievement.check_achievements 会自动从 user 上注入 `reset_count`
#   （见 services/achievement.py 的 ctx.setdefault("reset_count", ...)）。
#
#   但**全仓搜索没有任何 `reset_account` 的实现**：
#     · 没有 service 函数
#     · 没有任何 API 路由
#     · 没有一行代码会去改 `reset_count`
#   也就是说：这一整套东西（列 / 成就 / 注释引用）全都在等一个不存在的函数。
#   而前端的「上天台 → 重新开始」必须调用它，所以本文件把这块补上。
#
# 【重置的边界：什么该清、什么必须留】
#   ✅ 恢复：balance → INITIAL_BALANCE（100000）
#   ✅ 累加：reset_count += 1（成就系统靠它判定）
#   ✅ 清除：未平仓持仓（持仓没有历史价值；结算单通过 ON DELETE SET NULL 保留）
#   ✅ 取消：pending 限价单（挂单不该跨世留存）
#   ✅ 结清：未还贷款（否则一重开就欠钱，玩家无法开始）
#   ✅ 解冻：frozen → False（断线冻结是会话状态，不是处罚）
#   ❌ **不动 banned**（运营封禁）—— 理由见下
#   ❌ 不清成就（user_achievements 与结算单一样保留）
#   ❌ 不删结算单 / 成交记录（玩家的历史战绩要留着，成就也要用）
#
# 【前挑条件：随时可重置，仅 banned 例外】（本步由用户确认后变更）
#   旧规则是「必须资不抵债才能重置」。虽然它能防止「重置当成撤销键」，
#   但用户指出了一个更根本的问题：**它会诱导玩家为了重开而故意爆仓** ——
#   而本项目的教育目的正是「看清杠杆的后果」，
#   一条规则反过来鼓励玩家去爆仓，属于方向性错误。
#   而且用户最初的需求写的就是「随时可重置，会清空排行榜/资金/负债，但不清成就」。
#   因此现在的门槛是：只要没被封禁就能重置（详见 can_reset）。
#
#
#   ★ 频道资金独立（本次）后的边界：重置只作用于**大厅**。
#     频道是存档制的沙盒（D4），它的仓、钱包、成员关系都不因“重新开始”而变 ——
#     详见 reset_account 里第 1 步的长说明（旧实现会误删频道仓位）。
#
# 【为什么绝对不能在重置时清掉 banned（安全）】
#   与 users 模型把 frozen / banned 拆开是**同一个原因**（见 models/user.py 文件头）：
#   frozen 是「你掉线了」，banned 是「你不许玩了」。
#   如果重置顺手把 banned 也清掉，那么被超级导演封禁的玩家
#   只要去点一下「重新开始」就解封了 —— 封禁形同虚设。
#   因此这里显式**只**重置 frozen，并把这条约束写进测试。
#
# 【已知数据缺口（本步已修复）：重置无法清空「盈利榜」】
#   用户需求写的是「重置会清空排行榜」，但本函数**刻意保留结算单**
#   （成就与战绩统计需要它们），而盈利榜的口径恰恰是
#   Σ(settlements.pnl − settlements.fee)（见 services/leaderboard.py）——
#   于是重置后资金榜变了（余额回 100000），**盈利榜却纹丝不动**。
#
#   修复：每次重置写入 `users.stats_reset_at = 本次重置时刻`，
#   盈利榜只统计该时刻**之后**的结算单（见 leaderboard._reset_cutoff_filter）。
#   效果：结算单历史保留（成就可用），但盈利榜回到 0。
#   两条路都不断：排行干净 + 历史不丢。

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Dict, List, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import AccountResetNotAllowedError
from app.models.base import (
    INITIAL_BALANCE,
    LoanStatus,
    OrderStatus,
    PositionStatus,
)
from app.models.loan import Loan
from app.models.order import Order
from app.models.position import Position
from app.models.user import User
from app.services.achievement import EVENT_RESET, safe_check_achievements
# ★ 导入 liquidation 不会造成循环导入：
#   · liquidation.py 只依赖 achievement / position / trade
#   · 全仓只有 api/account.py 引用本模块（services 层无人反向引用）
#   本轮结局的判定规则只在 liquidation.decide_outcome_code 里有一份，
#   本模块**不重新实现**（两处各写一遍 = 两个真源，必然分叉）。
from app.services.liquidation import evaluate_run_outcome
from app.services.position import money
from app.services.wallet import get_balance

logger = logging.getLogger(__name__)

__all__ = [
    "ResetResult",
    "can_reset",
    "reset_account",
]


@dataclass
class ResetResult:
    """一次账号重置的结果（供 API 组装响应与前端展示「你重开了第几次」）。"""

    user_id: int
    #: 重置前的余额（可能是负数 —— 上天台的前提就是资不抵债）
    balance_before: Decimal = Decimal("0")
    #: 重置后的余额（= 初始资金）
    balance_after: Decimal = INITIAL_BALANCE
    #: 本次是第几次重置（累加后的值）
    reset_count: int = 0
    #: 被清除的未平仓持仓数
    closed_positions: int = 0
    #: 被取消的挂单数
    cancelled_orders: int = 0
    #: 被结清的贷款数
    cleared_loans: int = 0
    #: 已结清的贷款总欠款（本金 + 利息），便于前端展示「你被免掉了多少」
    waived_debt: Decimal = Decimal("0")
    #: 本次解锁的成就（供前端 toast）
    unlocked: List[Dict[str, Any]] = field(default_factory=list)

    # ---- 本轮结局（★ 重置**前**的状态判定，见 reset_account 第 0 步）----
    #: 'buji' | 'stay' | 'rooftop'
    outcome_code: str = "stay"
    #: 结局按钮文案（如「离开鹏城实验，前往布吉中学」）
    outcome_label: str = ""
    #: 判定时的总资产（= 重置前余额）
    outcome_assets: Decimal = Decimal("0")
    #: 判定时的总欠款（本金 + 利息）
    outcome_debt: Decimal = Decimal("0")
    #: 是否资不抵债（assets < debt）
    outcome_insolvent: bool = False

    def as_dict(self) -> Dict[str, Any]:
        """给 API 响应用的扁平字典（金额用 float，便于 JSON 序列化）。"""
        return {
            "user_id": self.user_id,
            "balance_before": float(self.balance_before),
            "balance_after": float(self.balance_after),
            "reset_count": self.reset_count,
            "closed_positions": self.closed_positions,
            "cancelled_orders": self.cancelled_orders,
            "cleared_loans": self.cleared_loans,
            "waived_debt": float(self.waived_debt),
            "unlocked": self.unlocked,
            "outcome_code": self.outcome_code,
            "outcome_label": self.outcome_label,
            "outcome_assets": float(self.outcome_assets),
            "outcome_debt": float(self.outcome_debt),
            "outcome_insolvent": self.outcome_insolvent,
        }


def can_reset(user: User) -> bool:
    """当前是否允许重置。

    **规则（用户已确认）：随时可重置，唯一例外是已被运营封禁。**

    为什么不再要求「资不抵债」（旧规则已废弃）：
      「只有资不抵债才能重置」会**诱导玩家为了重开而故意爆仓** ——
      而本项目的教育目的正是「看清杠杆的后果」，
      一条规则反过来鼓励玩家去爆仓，与设计初衷直接相背。
      而且用户最初的需求写的就是「随时可重置」。

    为什么封禁仍是例外：
      封禁（banned）是**运营处罚**，不是游戏状态。
      若被封禁的玩家点一下「重新开始」就能继续玩，封禁就形同虚设。
      （注意与 frozen 区分：断线冻结是会话状态，重置会解除它。）

    :return: True 表示可以重置
    """
    return not user.banned


async def reset_account(
    session: AsyncSession,
    user: User,
    *,
    now: Optional[datetime] = None,
) -> ResetResult:
    """重置账号到初始状态（设计文档 9.3）。

    :param now: 当前时间（测试注入用；默认取 UTC now）
    :raises AccountResetNotAllowedError: 账号已被运营封禁（banned）

    ⚠️ **前挑条件已于本步变更**：旧规则是「必须资不抵债」，
       现改为「随时可重置，仅 banned 例外」。变更理由（用户的理由，已采纳）：
         「只有资不抵债才能重置」会让玩家为了重开**故意去爆仓**，
         而本项目的教育目的正是「看清杠杆的后果」—— 规则反而鼓励了爆仓，
         属于方向性错误。且用户最初的需求写的就是「随时可重置」。
       详情见 core/exceptions.AccountResetNotAllowedError 的"裁定变更"段。

    ⚠️ 调用方（api/account.py）**不要**在本函数之外重复校验，
       否则门槛就分成了两处，将来改规则必然漏改一处。
    """
    if not can_reset(user):
        raise AccountResetNotAllowedError(
            "账号已被封禁，无法重置（请联系超级导演）",
            reason="banned",
            banned=True,
        )

    stamp = now or datetime.now(timezone.utc).replace(tzinfo=None)
    result = ResetResult(
        user_id=user.id,
        # ★ 大厅余额（本函数只重置大厅）：显式传 None 表明域 ——
        #   而不是靠“user.balance 就是 Mode A”这个巧合（那正是本次要清理的写法）。
        balance_before=money(await get_balance(session, user, None)),
    )

    # ------------------------------------------------------------------
    # 0) 【必须在任何修改之前】记录「本轮以什么结局结束」
    # ------------------------------------------------------------------
    # ★ 顺序至关重要：下面的第 4 步会把 balance 改回初始资金、
    #   第 3 步会把贷款标记为已还清。若把结局判定放到它们之后，
    #   读到的是「10 万余额 + 0 欠款」→ 结局永远是 stay，
    #   而且**不会报任何错**（前端只是永远显示「留在深圳实验」）。
    #
    # ★ 复用 liquidation 的判定树而不是在这里重写：
    #   爆仓时与重置时必须是**同一套**规则（设计文档 9.2），
    #   两处各写一份必然分叉（那正是 docs/09 记的那类静默失效）。
    outcome = await evaluate_run_outcome(session, user)
    result.outcome_code = outcome.code
    result.outcome_label = outcome.label
    result.outcome_assets = outcome.total_assets
    result.outcome_debt = outcome.total_debt
    result.outcome_insolvent = outcome.is_insolvent

    # ------------------------------------------------------------------
    # 1) 清除未平仓持仓（**仅限大厅** — 频道资金独立）
    # ------------------------------------------------------------------
    # 直接删除而不是标记 closed：
    #   · 持仓表没有历史价值（成交记录 trades 才是历史）
    #   · settlements.position_id 是 ON DELETE SET NULL，删持仓不会破坏结算历史
    #     （见 models/settlement.py 的注释：「重置账号时会删除持仓，但结算单要留着」）
    #
    # ★★ 为什么必须加上 `channel_id IS NULL`（本次改造发现并修正的缺口）：
    #   旧实现把**全部域的持仓**都删了 —— 而重置是**大厅**的叙事行为
    #   （“上天台 → 重新开始”），它只该重置大厅那一局。
    #   而频道是**存档制**的沙盒（D4：再次进入保留余额），
    #   玩家在频道里的仓、钱包、成员关系属于另一个账户。
    #   不加这个条件的话，把大厅重置一次会**静默把频道仓位全部删掉**，
    #   而频道钱包里的钱却还在（钱与仓对不上），玩家完全无法理解发生了什么。
    #
    # ⚠️ 同一道理适用于本函数里所有“清场”动作：全部只作用于大厅。
    #    频道余额本身**不重置**（它归导演的初始资金管，不归“重新开始”管）：
    #    若将来要“重置频道存档”，那是另一个动作，要新开编号裁定。
    open_positions = (
        await session.execute(
            select(Position).where(
                Position.user_id == user.id,
                Position.channel_id.is_(None),
                Position.status == PositionStatus.OPEN,
            )
        )
    ).scalars().all()

    for position in open_positions:
        await session.delete(position)
    result.closed_positions = len(open_positions)

    # ------------------------------------------------------------------
    # 2) 取消挂单中的限价单（**仅限大厅**，理由同第 1 步）
    # ------------------------------------------------------------------
    # 保留行（标记 cancelled），因为「我的订单」列表要能看到历史撤单；
    # 若直接删除，玩家会觉得记录莫名其妙少了几条。
    pending_orders = (
        await session.execute(
            select(Order).where(
                Order.user_id == user.id,
                Order.channel_id.is_(None),
                Order.status == OrderStatus.PENDING,
            )
        )
    ).scalars().all()

    for order in pending_orders:
        order.status = OrderStatus.CANCELLED
        order.cancelled_at = stamp
    result.cancelled_orders = len(pending_orders)

    # ------------------------------------------------------------------
    # 3) 结清未还贷款（免债）
    # ------------------------------------------------------------------
    # 为什么是「标记已还清」而不是删除：
    #   · 成就「花呗少年」系列按累计借款额判定，需要保留历史
    #   · 逾期调度任务按 status=active 筛选，标记 repaid 后自然不再被扫到
    active_loans = (
        await session.execute(
            select(Loan).where(
                Loan.user_id == user.id,
                Loan.status == LoanStatus.ACTIVE,
            )
        )
    ).scalars().all()

    waived = Decimal("0")
    for loan in active_loans:
        waived += money(loan.remaining) + money(loan.interest)
        loan.remaining = money(0)
        loan.interest = money(0)
        loan.status = LoanStatus.REPAID
        loan.repaid_at = stamp
        # 期限一并清掉：否则逾期巡检可能仍把它当作「曾逾期」的依据
        loan.due_at = None
    result.cleared_loans = len(active_loans)
    result.waived_debt = money(waived)

    # ------------------------------------------------------------------
    # 4) 重置余额与次数，解冻（★ 不解封，见文件头说明）
    # ------------------------------------------------------------------
    # ★ 只重置**大厅**余额（users.balance）。频道钱包（channel_accounts）
    #   属于另一个账户，不属于“重新开始”的范围（见第 1 步的长说明）。
    #   通过 wallet 抽象层写入，保持“余额只能从一处改”的约束。
    from app.services.wallet import set_balance  # 延迟导入：避免与 position 循环

    await set_balance(session, user, INITIAL_BALANCE, channel_id=None)
    user.reset_count = (user.reset_count or 0) + 1
    # ★ 统计起点 = 本次重置时刻。盈利榜只统计它之后的结算单，
    #   从而实现「重置清空排行榜」的需求（而结算单本身保留，见 models/user.py 说明）。
    user.stats_reset_at = stamp
    # 只解冻 frozen（会话状态）；**不要**动 banned（运营封禁）
    user.frozen = False
    result.reset_count = user.reset_count
    result.balance_after = INITIAL_BALANCE

    # 先 flush 让 user.reset_count 落到会话里 —— 成就判定会从 user 上读它
    # （achievement ctx.setdefault("reset_count", user.reset_count)），
    # 不 flush 的话读到的是旧值，重置类成就要到下一次才解锁。
    await session.flush()

    # ------------------------------------------------------------------
    # 5) 成就判定（reset 类）
    # ------------------------------------------------------------------
    # 已知缺口（**不属本次修复范围**，如实记录）：
    #   成就「实验之路春常在 / 布吉人 / 欸庄家」需要 ctx["last_3_outcomes"]，
    #   即「最近三次重开后的去向列表（buji / stay / rooftop）」。
    #   但 buji 与 stay 这两种去向**没有落库**（models/rooftop.py 明确写着
    #   「三种去向中只有 rooftop 落库」），因此这个上下文真的算不出来 ——
    #   需要新增存储才能实现。属于既有设计缺口，本函数照实不传该键，
    #   三条 reset_3_* 成就会因此永不触发（而不是错误地乱触发）。
    unlocked_records = await safe_check_achievements(
        session,
        user,
        EVENT_RESET,
        {
            "reset_count": user.reset_count,
            "balance_before": float(result.balance_before),
        },
    )
    result.unlocked = [
        {
            "code": item.code,
            "name": item.name,
            "description": getattr(item, "description", None),
        }
        for item in unlocked_records
    ]

    logger.warning(
        "账号已重置 user=%s 第 %s 次：余额 %s → %s，本轮结局 %s，清除持仓 %d 笔 / 挂单 %d 笔 / 结清贷款 %d 笔（免债 %s），统计起点 %s",
        user.id,
        result.reset_count,
        result.balance_before,
        result.balance_after,
        result.outcome_code,
        result.closed_positions,
        result.cancelled_orders,
        result.cleared_loans,
        result.waived_debt,
        stamp,
    )

    return result

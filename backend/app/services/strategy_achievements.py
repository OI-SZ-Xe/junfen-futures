# 文件路径: backend/app/services/strategy_achievements.py
# 用途: AI 量化成就的**唯一挂点模块** —— 把「策略域发生了什么」翻译成一次成就判定。
#
# 为什么需要这个文件（而不是在各调用点直接调 safe_check_achievements）
# ------------------------------------------------------------------
#   策略类成就的调用点有 5 处：API 层状态跃迁 / 入金 / 强制平仓、runner 开仓 / 平仓、
#   以及 run_all_strategies 的时长巡检。如果每处自己拼 data 字典，必然出现：
#     · 同一个量在不同调用点取了不同的字段名（"ai_cost" vs "cumulative_ai_cost"）；
#     · 某处漏传一个键 → 该成就永远不解锁，而**不会报错**（handler 缺字段一律 False）。
#   两者都是 docs/09 S7/S8 那一族（同一个量两套口径 / 静默少一块）。
#   所以：**上下文只在这里组装**，调用点只负责说明"发生了什么"。
#
# 性能约定（用户明确要求：不要在 runner 里引入阻塞 SQL）
# ------------------------------------------------------------------
#   · 全部走 `include_counters=False` —— 跳过 achievement.build_context 里那 4 个
#     count 聚合（策略类成就一个都不用它们）。
#   · 每次判定仍需 2 个查询（achievements 定义表 + 该用户已解锁集合），这是
#     check_achievements 的固有成本，且都是走索引的窄查询。
#   · **不放进 tick**：本模块的调用点是「状态跃迁 / 开仓 / 平仓 / 每分钟一次的批量巡检」，
#     都不是 500ms 的行情 tick。
#   · 批量巡检按 **user 去重**：同一玩家有多条策略时，每分钟只判一次。
#
# ⚠️ 本模块全部函数都**永不抛异常**（safe_check_achievements 内部已兜住）。
#    成就失败绝不能影响「下单 / 平仓 / 入金 / 状态跃迁」这些主操作。

from __future__ import annotations

import logging
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Dict, List, Optional, Sequence

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.base import StrategyStatus
from app.models.position import Position
from app.models.strategy import Strategy
from app.models.user import User
from app.services.achievement import (
    EVENT_STRATEGY_CLOSE,
    EVENT_STRATEGY_DEPOSIT,
    EVENT_STRATEGY_OPEN,
    EVENT_STRATEGY_RUN,
    EVENT_STRATEGY_STATUS,
    safe_check_achievements,
)
from app.services.position import money, open_only, unrealized_pnl
from app.services.strategy_engine import get_strategy_meta

logger = logging.getLogger(__name__)

__all__ = [
    "notify_status_change",
    "notify_deposit",
    "notify_close",
    "notify_open",
    "notify_run",
    "MIN_TIER_RUN_SECONDS",
]

#: 「全栈韭菜」要求的单引擎最短运行时长（秒）。
#: ★ 与 constants.py 里成就 trigger 的 `min_seconds` 是**同一个数字**，
#:   但两边含义不同：
#:     · trigger 里的是「判定阈值」（数据，可改）；
#:     · 这里的是「统计口径」（哪些 tier 算"跑过"，是查询条件）。
#:   若只改 trigger 而不改这里，会出现「阈值调小了但统计仍按 60 秒筛」——
#:   表现为改了配置却毫无变化。两处都改才是真的改了。
MIN_TIER_RUN_SECONDS: int = 60


def _now_utc() -> datetime:
    """当前 UTC（naive），与项目其它地方的 DATETIME 列口径一致。"""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _status_value(strategy: Strategy) -> str:
    """状态统一转字符串（枚举 / 字符串都要能处理，JSON 里可能已经是 str）。"""
    status = strategy.status
    return status.value if hasattr(status, "value") else str(status)


# ===========================================================================
# 1. 状态跃迁（start / pause / resume / stop / 算力不足 / 爆仓 / 强制平仓）
# ===========================================================================
async def notify_status_change(
    session: AsyncSession,
    user: User,
    strategy: Strategy,
    *,
    manual_pause: bool = False,
) -> None:
    """策略状态变化后判一次成就（#4 人工智障 / #7 赛博卒子 / #9 赛博久留美 / #12 我早有预料）。

    :param manual_pause: 是否是**玩家亲手**按的暂停。
        ★ 只有它为 True 时才会去算「距上一次黑天鹅多少秒」——
          因为 runner 的离线自动暂停不算「早有预料」（人不在，谈不上预判），
          而且那样每分钟都要多一次查询。

    ★ 为什么 #4/#7/#9 全都挂在同一个事件上：
      它们的判定依据都是「策略到了某个状态」，差别只是附加条件
      （爆仓 / 算力不足且池子见底 / 爆仓且主账户还有钱）。
      拆成三个事件会让三处调用点各自决定"该发哪个"，
      而「一次状态变化只发生一件事」—— 让 handler 去比条件更不容易漏。
    """
    data: Dict[str, Any] = {
        "strategy_status": _status_value(strategy),
        # 池子余额：判 #7「池子 < 100」用
        "pool": money(strategy.margin_pool),
        # ★ balance 由 build_context 自动补（user.balance），判 #9「主账户 > 10 万」用
    }

    if manual_pause:
        seconds = await _seconds_since_last_black_swan(session)
        if seconds is not None:
            data["seconds_before_black_swan"] = seconds

    await safe_check_achievements(
        session,
        user,
        EVENT_STRATEGY_STATUS,
        data,
        include_counters=False,
    )


async def _seconds_since_last_black_swan(session: AsyncSession) -> Optional[Decimal]:
    """距上一次黑天鹅触发的秒数；从未触发 / 查询失败都返回 None。

    ★ 为什么要查 `channel_events` 而不是读内存：
      `event_task._state.last_black_swan_trigger` 是**进程内**状态，
      多 worker 部署下每个进程一份、重启即丢 —— 用它判成就等于让结果
      取决于「玩家恰好连到哪个 worker」。而黑天鹅事件本身是**落库**的
      （channel_events，channel_id=None 表示 Mode A 的全局事件）。
    ★ 为什么用 ts（毫秒）而不是 created_at：ts 是事件**发生时刻**的语义字段，
      created_at 是入库时刻（异步写入可能晚几秒）。
    ★ 极限情况：黑天鹅每 3600s 冷却、500ms 一次 tick —— 这张表增长很慢，
      而本查询走 (event_type, ts) 的过滤 + ts 倒序取一条。
      ⚠️ 若这条查询失败（表缺失 / DB 抖动），返回 None → 该成就本次不解锁，
         但**不影响暂停操作本身**（异常在上层被 safe_check 兜住，
         这里再兜一层是防止它把 data 组装搞崩）。
    """
    try:
        from app.models.base import EventType
        from app.models.event import ChannelEvent

        stmt = (
            select(ChannelEvent.ts)
            .where(ChannelEvent.event_type == EventType.BLACK_SWAN)
            .order_by(ChannelEvent.ts.desc())
            .limit(1)
        )
        row = (await session.execute(stmt)).scalars().first()
        if row is None:
            return None
        last_ms = int(row)
        now_ms = int(_now_utc().replace(tzinfo=timezone.utc).timestamp() * 1000)
        return Decimal(max(now_ms - last_ms, 0)) / Decimal(1000)
    except Exception as exc:  # noqa: BLE001 - 查不到就是"没触发过"，不影响主流程
        logger.debug("查询黑天鹅时间失败（成就判定跳过该条件）：%s", exc)
        return None


# ===========================================================================
# 2. 入金（#6 火力不足恐惧症）
# ===========================================================================
async def notify_deposit(
    session: AsyncSession,
    user: User,
    strategy: Strategy,
    amount: Decimal,
) -> None:
    """给策略池入金后判一次成就。

    ★ 传的是**本次**入金金额，不是 deposited_total（累计净入金）——
      #6 的语义是"单次灌一大笔"，用累计口径会让分 10 次各存 10 万也算达标。
    """
    await safe_check_achievements(
        session,
        user,
        EVENT_STRATEGY_DEPOSIT,
        {"deposit_amount": money(amount)},
        include_counters=False,
    )


# ===========================================================================
# 3. 平仓（#1 赛博包身工 / #2 反向印钞机 / #3 赛博叛徒）
# ===========================================================================
async def notify_close(
    session: AsyncSession,
    user: User,
    strategy: Strategy,
) -> None:
    """策略仓平仓后判一次成就（AI 自己平、玩家强制平、爆仓都算）。

    ★ 用**单策略**的 cumulative_ai_cost / cumulative_pnl（拍板 Q2），
      而不是把玩家所有策略加起来。
    ★ 时机：必须在 cumulative_pnl 已经更新**之后**调用（runner 与 force_close
      都在更新后调用；顺序错了会拿上一轮的盈亏去判，表现为"永远差一步"）。
    """
    await safe_check_achievements(
        session,
        user,
        EVENT_STRATEGY_CLOSE,
        {
            "ai_cost": money(strategy.cumulative_ai_cost),
            "strategy_pnl": money(strategy.cumulative_pnl),
        },
        include_counters=False,
    )


# ===========================================================================
# 4. 开仓（#11 顶级对冲）
# ===========================================================================
async def notify_open(
    session: AsyncSession,
    user: User,
    strategy: Strategy,
) -> None:
    """策略仓开仓后判一次成就。

    ★ 「反向单且两边都亏」需要：手动仓 + 策略仓 + 现价。
      调用点（runner 的 _do_buy 之后）刚好三样都在手上，
      所以在这里算好一个布尔标记传下去，而不是让 handler 自己查库
      （handler 保持纯函数，见 achievement.py 的说明）。
    """
    both_losing = await _hedge_both_losing(session, user.id)
    await safe_check_achievements(
        session,
        user,
        EVENT_STRATEGY_OPEN,
        {"hedge_both_losing": both_losing},
        include_counters=False,
    )


async def _hedge_both_losing(session: AsyncSession, user_id: int) -> bool:
    """玩家同时持有「手动仓」与「策略仓」，两者方向相反且都在亏。

    ★ 为什么要同品种：不同品种之间谈"反向"没有意义
      （数学上相关性可能是正的，拿着语文多单 + 英语空单不叫对冲）。
    ★ 为什么要「都在亏」：一边赚一边亏那是正常的对冲结果，
      成就叫「顶级对冲」是在调侃"两边都押错"。
    ★ 取当前浮亏用 unrealized_pnl(position)（内部默认取现价缓存），
      与持仓页显示的浮亏同源 —— 不会出现"成就认为在亏、页面显示在赚"。
    """
    from app.services.position import fetch_open_positions

    try:
        positions = open_only(await fetch_open_positions(session, user_id))
    except Exception as exc:  # noqa: BLE001 - 查持仓失败就判不了，不是错误
        logger.debug("对冲判定取持仓失败：%s", exc)
        return False

    manual = [p for p in positions if p.strategy_id is None]
    auto = [p for p in positions if p.strategy_id is not None]
    if not manual or not auto:
        return False

    # 手动仓按品种归组（同品种可能有历史多笔）
    manual_by_symbol: Dict[str, List[Position]] = {}
    for p in manual:
        manual_by_symbol.setdefault(p.symbol, []).append(p)

    for auto_pos in auto:
        for manual_pos in manual_by_symbol.get(auto_pos.symbol, []):
            if _side(manual_pos) == _side(auto_pos):
                continue  # 同向，不是对冲
            if unrealized_pnl(manual_pos) < 0 and unrealized_pnl(auto_pos) < 0:
                return True
    return False


def _side(position: Position) -> str:
    """持仓方向统一成字符串（long / short）。"""
    side = position.side
    return side.value if hasattr(side, "value") else str(side)


# ===========================================================================
# 5. 每分钟的批量巡检（#5 全自动睡后收入 / #8 全栈韭菜）
# ===========================================================================
async def notify_run(
    session: AsyncSession,
    user: User,
    strategies: Sequence[Strategy],
) -> None:
    """周期性检查「运行时长」类成就（由 run_all_strategies 调用，**按 user 去重**）。

    :param strategies: 该用户**全部**策略（不只是 running 的）——
        「全栈韭菜」要算"曾经跑过"的 tier，已停止的策略也要算进去。

    ★ 为什么不在 run_strategy 里判：那是「每个策略每分钟」，
      会导致 N 个策略 × 每分钟各一次成就判定。这里按 user 聚合后只需一次。
    ★ 为什么"不放进 tick"：tick 是 500ms，成就判定有 2 次数据库查询，
      放进去等于每秒 4 次无意义查询。
    """
    now = _now_utc()

    # ---- #5：单策略连续运行时长（只看 running 的）----
    running_seconds = Decimal("0")
    for item in strategies:
        if _status_value(item) != StrategyStatus.RUNNING.value:
            continue
        if item.started_at is None:
            # ★ started_at 为 NULL 表示"不知道何时开始"（迁移前的存量数据兜底失败，
            #   或某个新路径忘了写）。此时**不猜**：不参与时长判定。
            #   宁可让玩家少拿一个成就，也不要发一个凭空的。
            continue
        elapsed = (now - item.started_at).total_seconds()
        if elapsed > running_seconds:
            running_seconds = Decimal(str(elapsed))

    # ---- #8：哪些 tier 真的跑过 ≥ MIN_TIER_RUN_SECONDS ----
    qualified: List[str] = []
    for item in strategies:
        if item.started_at is None:
            continue
        # ★ 「跑过多久」用 last_run_at - started_at 来量：
        #   · 一次 AI 分析都没跑过（last_run_at 为空）→ 不算；
        #   · 策略现在也在跑（last_run_at 可能刚更新）→ 用它即可；
        #     若刚启动还没跑过一轮，用 now 兜底会让"刚开一秒"就被算成跑过，
        #     所以这里仍然只认 last_run_at。
        if item.last_run_at is None:
            continue
        span = (item.last_run_at - item.started_at).total_seconds()
        if span < MIN_TIER_RUN_SECONDS:
            continue
        try:
            tier = get_strategy_meta(item.strategy_code)["tier"]
        except Exception:  # noqa: BLE001 - 代码已下架的策略查不到 tier，跳过
            continue
        if tier not in qualified:
            qualified.append(str(tier))

    await safe_check_achievements(
        session,
        user,
        EVENT_STRATEGY_RUN,
        {
            "running_seconds": running_seconds,
            "qualified_tiers": qualified,
            # ★ 显式给 balance：虽然 build_context 也会补，但这里传的对象是
            #   "该用户"，与其它事件口径一致，便于排查。
            "balance": money(user.balance),
        },
        include_counters=False,
    )

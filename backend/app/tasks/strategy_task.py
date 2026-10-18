# 文件路径: backend/app/tasks/strategy_task.py
# 用途: AI 策略调度任务 —— 每 60 秒跑一遍所有 running 的策略。
#
# 设计说明
# ------------------------------------------------------------------
# 【为什么是 60 秒】
#   需求硬性要求「AI 每 60 秒分析 1 次，每次扣算力点」。
#   算力计费是「每次分析 1 点」，所以这个周期同时也是**计费周期** ——
#   它不能像 tick（500ms）那样密集，否则 1 点/分钟就变成 1 点/0.5 秒，
#   玩家投 10000 点会在 1.4 小时内烧完，而文档写的是 7 天。
#   ⇒ 周期与「点数/分钟」是**同一个数的两面**，改一个必须改另一个。
#
# 【为什么不用 asyncio.sleep 循环】
#   与其他 job 一致走 APScheduler：
#     · max_instances=1 保证上一轮没跑完不会自我堆叠；
#     · coalesce=True 让卡顿恢复后只跑一次，而不是补跑十几次
#       （补跑会**连续扣十几次算力**，玩家会觉得钱被偷了）。
#
# 【为什么单独一个 session】
#   一条策略的异常不能让整轮回滚（否则另外九条 AI 白跑一分钟、还算不上账）。
#   ⚠️ 但也不能每条策略一个 session：那样“扣算力 + 下单”就不再是原子的 ——
#      扣了钱但下单失败，玩家白付一次费。
#   ⇒ 折中：**整轮一个 session**，单条策略的异常在 services/strategy_runner
#      内部被捕获（它已经这么做了），只有写日志这种极端情况会污染事务。
#
# 【降级行为】
#   DB 不可用时本任务**静默跳过**（不抛异常、不重试）：
#   策略晚一分钟分析不会造成任何损失 —— 而如果在这里抛异常，
#   调度器会每分钟打一次堆栈，把真正的告警泼掉。

from __future__ import annotations

import logging
from typing import Optional

from app.core.db_guard import db_available_now
from app.core.database import session_scope

logger = logging.getLogger(__name__)

__all__ = ["STRATEGY_INTERVAL_S", "run_strategy_task"]

#: 策略分析周期（秒）—— 与需求「每分钟扣算力」一致，不要随意改（见文件头说明）
STRATEGY_INTERVAL_S: int = 60


async def run_strategy_task() -> int:
    """跑一遍所有 running 的策略。

    :return: 实际执行过的策略数（DB 不可用时为 0）

    ★ 返回计数而不是 None：调度器把它打进日志，
      排查「AI 今天没动」时第一眼看的就是这个数
      （0 = 根本没跑；非 0 = 跑了但都在 hold）。
    """
    if not db_available_now():
        # 预期内的降级：只记 debug，不打堆栈（见 core/circuit 的说明）
        logger.debug("策略任务跳过：数据库当前不可用（已熔断）")
        return 0

    try:
        async with session_scope() as session:
            from app.services.strategy_runner import run_all_strategies

            ran = await run_all_strategies(session)
            # ★ 服务层只 flush，事务边界在这里 —— 一次 commit 覆盖
            #   “扣算力 + 下单 + 写日志”，不会出现只扣钱不下单的中间态。
            await session.commit()
    except Exception:  # noqa: BLE001 - 整轮失败也不该让调度器崩掉
        logger.exception("策略任务执行失败")
        return 0

    if ran:
        logger.debug("策略任务完成：本轮执行 %d 条", ran)
    return ran


async def run_strategy_liquidation_task() -> int:
    """策略仓爆仓巡检（与主巡检同频，由 tick 任务驱动，这里只提供独立入口）。

    ★ 为什么还需要这个独立入口：
      tick 任务的巡检已经覆盖了策略仓（按 strategy_id 分组），
      但**手动触发一次的运维能力**仍然需要（调试 / 回放 / 应急）。
      它不注册到调度器里 —— 注册了就会与 tick 重复巡检，
      导致同一笔仓在一秒内被两次 close_position（第二笔会被守卫拦住，
      但会多一条 error 日志，反而干扰排查）。
    """
    if not db_available_now():
        return 0

    from sqlalchemy import select

    from app.models.base import StrategyStatus
    from app.models.strategy import Strategy
    from app.services.liquidation import check_strategy_liquidation

    checked = 0
    async with session_scope() as session:
        stmt = select(Strategy).where(
            Strategy.status.in_(
                [
                    StrategyStatus.RUNNING.value,
                    StrategyStatus.PAUSED.value,
                    StrategyStatus.INSUFFICIENT_FUNDS.value,
                ]
            )
        )
        strategies = list((await session.execute(stmt)).scalars().all())
        for strategy in strategies:
            try:
                await check_strategy_liquidation(session, strategy)
                checked += 1
            except Exception:  # noqa: BLE001 - 单条隔离
                logger.exception("策略 %s 爆仓巡检失败", strategy.id)
        await session.commit()
    return checked

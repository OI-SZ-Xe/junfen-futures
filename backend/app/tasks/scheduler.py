# 文件路径: backend/app/tasks/scheduler.py
# 用途: APScheduler 调度器 —— 注册并驱动 4 类后台任务，与 FastAPI lifespan 集成。
#
# 设计说明
# ------------------------------------------------------------------
# 【8 个任务与节奏】
#   tick      每 TICK_INTERVAL_MS（默认 500ms） 推进行情 + 撮合 + 爆仓巡检 + WebSocket 广播
#   event     每 60 秒                           检查小测/月考/期末/适应性/黑天鹅 + 广播事件与新闻
#   dividend  每 5 分钟                          班级与体育分红（体育每两轮一次）
#   loan      每 30 秒                           贷款计息（逾期扫描按小时节流）
#   health    每 30 秒                           依赖恢复探针（熔断开启时主动探测 DB/Redis）
#   presence  每 15 秒                           在线状态巡检（断线冻结资金 / 重连解冻）
#   channel_tick 每 TICK_INTERVAL_MS（频道版）      推进 Mode B / C 频道行情（每频道一个引擎）
#   cleanup   每 TICK_CLEANUP_INTERVAL_S（1 小时）  ticks 表保留策略（删过期行情）
#   strategy  每 60 秒                             AI 策略分析（计费 + 信号 + 自动下单）
#
# 【单实例 + 合并 + 宽限】（job_defaults）
#   max_instances=1    上一轮没跑完就不开新的一轮，避免 500ms 任务自我堆叠
#   coalesce=True      服务器卡顿后恢复时，错过的多次执行合并成一次，不补偿性连打
#   misfire_grace_time 允许的迟到宽限；超出则跳过该次（宁可丢一帧，不要积压）
#
# 【异常隔离】
#   所有 job 都经 run_job_guarded() 包裹：记录耗时、捕获异常、统计失败次数。
#   任务函数内部也各自做了 try/except（见各 task 文件），这里是最外层兜底，
#   双层保险确保「单个 tick 崩溃不会拖停整个调度器」。
#
# 【与 FastAPI 集成】
#   推荐用 lifespan 上下文管理器：
#
#       @asynccontextmanager
#       async def lifespan(app: FastAPI):
#           async with scheduler_lifespan():
#               yield
#
#   也可以在启动/关闭钩子里分别调用 start_scheduler() / await stop_scheduler()。

from __future__ import annotations

import logging
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, AsyncIterator, Awaitable, Callable, Dict, List, Optional

from apscheduler.job import Job
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.interval import IntervalTrigger

from app.core.config import get_settings
from app.tasks.dividend_task import run_dividend_task
from app.tasks.event_task import run_event_check
from app.tasks.health_task import run_health_probe
from app.tasks.loan_task import run_loan_task
from app.tasks.tick_task import run_tick

logger = logging.getLogger(__name__)

settings = get_settings()

__all__ = [
    "JOB_TICK",
    "JOB_EVENT",
    "JOB_DIVIDEND",
    "JOB_LOAN",
    "JOB_HEALTH",
    "JOB_PRESENCE",
    "JOB_CHANNEL_TICK",
    "JOB_CLEANUP",
    "JOB_STRATEGY",
    "EVENT_CHECK_INTERVAL_S",
    "DIVIDEND_CHECK_INTERVAL_S",
    "LOAN_TICK_INTERVAL_S",
    "HEALTH_PROBE_INTERVAL_S",
    "PRESENCE_SWEEP_INTERVAL_S",
    "CLEANUP_INTERVAL_S",
    "get_scheduler",
    "register_jobs",
    "start_scheduler",
    "stop_scheduler",
    "scheduler_lifespan",
    "scheduler_health",
    "reset_scheduler",
]

# ===========================================================================
# 任务 ID 与周期常量
# ===========================================================================
JOB_TICK: str = "tick"
JOB_EVENT: str = "event"
JOB_DIVIDEND: str = "dividend"
JOB_LOAN: str = "loan"
JOB_HEALTH: str = "health"
JOB_PRESENCE: str = "presence"

# 频道行情推进（Mode B / Mode C）。
# 与 Mode A 的 tick 同频（500ms）：两种模式对玩家应该是同一套“手感”，
# 且它只遍历内存注册表（无 DB / Redis 往返），成本极低。
JOB_CHANNEL_TICK: str = "channel_tick"

# ticks 表保留策略（删过期行情，防数据库无上限增长）。
# ★ 它跑得**很稀疏**（默认 1 小时一次），与 500ms 的 tick 完全不在一个量级：
#   保留 48h 时，每小时只需删掉约一个小时的 7900 行 —— 开销可忽略。
JOB_CLEANUP: str = "cleanup"

# AI 量化策略分析（2026-10-16）。
#
# ★★ 60 秒不是一个“取个整数”的选择，而是**计费口径本身**：
#   算力单价是「点/分钟」，每跑一轮扣一次。改这个周期而不改单价，
#   等价于静默涨价/降价（比如改成 30 秒 = 每分钟扣 2 次）。
#   因此它与 services/strategy_runner 的计价逻辑是**同一个数的两面**。
JOB_STRATEGY: str = "strategy"

# tick 间隔直接来自配置（TICK_INTERVAL_MS = 500）
TICK_INTERVAL_MS: int = settings.TICK_INTERVAL_MS

# 事件任务每分钟检查一次：用「上次触发 + 间隔 ≤ 现在」判定是否到点，
# 因此 60 秒的检查周期只会让触发晚最多 60 秒，不会漏触发（见 event_task 说明）。
EVENT_CHECK_INTERVAL_S: int = 60

# 分红任务每 5 分钟唤醒（班级每轮发；体育由任务内部按 10 分钟节流）
DIVIDEND_CHECK_INTERVAL_S: int = 300

# 贷款任务每 30 秒（与计息周期一致）
LOAN_TICK_INTERVAL_S: int = 30

# 恢复检测探针每 30 秒一次。
# 它的职责：在熔断开启时主动探测依赖是否恢复（因为热路径已经不再发起连接）。
# 健康时完全零开销；必须在 tick 之前注册（见 register_jobs 里的说明）。
HEALTH_PROBE_INTERVAL_S: int = settings.HEALTH_PROBE_INTERVAL_S

# 在线状态巡检：断线超过 WS_OFFLINE_FREEZE_S 的用户将被冻结资金（设计文档 11.6），
# 重新上线的用户会被解冻。扫描很快（只查「本进程见过的用户」），故 15 秒一次。
PRESENCE_SWEEP_INTERVAL_S: int = settings.WS_PRESENCE_SWEEP_INTERVAL_S

# ticks 表清理间隔（秒）：来自配置 TICK_CLEANUP_INTERVAL_S（默认 3600 = 1 小时）。
CLEANUP_INTERVAL_S: int = settings.TICK_CLEANUP_INTERVAL_S

# AI 策略分析周期（秒）。
# ★★ 它与「单次算力」共同决定花费速度（1 点/分钟 ⇔ 每 60s 扣 1 点），
#   两边必须一起改，否则就是静默调价。见 tasks/strategy_task 文件头。
STRATEGY_INTERVAL_S: int = 60


# ===========================================================================
# 运行统计（供健康检查与监控）
# ===========================================================================
@dataclass
class JobStats:
    """单个任务的运行统计。"""

    name: str
    runs: int = 0
    failures: int = 0
    last_started_ms: int = 0
    last_duration_ms: float = 0.0
    last_error: Optional[str] = None


_stats: Dict[str, JobStats] = {}


def _stat_for(name: str) -> JobStats:
    """获取（惰性创建）某任务的统计对象。"""
    if name not in _stats:
        _stats[name] = JobStats(name=name)
    return _stats[name]


# ===========================================================================
# 调度器单例
# ===========================================================================
_scheduler: Optional[AsyncIOScheduler] = None


def get_scheduler() -> AsyncIOScheduler:
    """获取（惰性创建）全局调度器实例。"""
    global _scheduler
    if _scheduler is None:
        _scheduler = AsyncIOScheduler(
            timezone="UTC",
            job_defaults={
                "max_instances": 1,     # 不重叠执行，防止慢任务自我堆叠
                "coalesce": True,       # 卡顿恢复后把错过的多次合并成一次
                "misfire_grace_time": 5,  # 默认宽限 5 秒，单个 job 可覆盖
            },
        )
        logger.info("APScheduler 已创建（timezone=UTC）")
    return _scheduler


def reset_scheduler() -> None:
    """丢弃调度器单例（测试用）。

    ⚠️ 调用前请先 await stop_scheduler()，否则可能留下未关闭的调度器。
    """
    global _scheduler, _stats
    _scheduler = None
    _stats = {}


# ===========================================================================
# 任务包装（异常隔离 + 计时）
# ===========================================================================
async def run_job_guarded(
    name: str,
    func: Callable[[], Awaitable[Any]],
) -> Optional[Any]:
    """执行一个任务函数，捕获所有异常并记录耗时统计。

    :return: 任务返回值；失败时返回 None

    这是最外层兜底：即便任务函数内部漏了 try/except，
    异常也只会记录在案，不会冒泡到 APScheduler 的默认日志里丢失上下文。
    """
    stats = _stat_for(name)
    stats.runs += 1
    stats.last_started_ms = int(time.time() * 1000)
    started = time.perf_counter()

    try:
        result = await func()
        return result
    except Exception as exc:  # noqa: BLE001 - 最外层兜底，必须吞掉一切
        stats.failures += 1
        stats.last_error = f"{type(exc).__name__}: {exc}"
        logger.exception("任务 %s 执行失败", name)
        return None
    finally:
        stats.last_duration_ms = round((time.perf_counter() - started) * 1000, 2)


# 各任务的包装器（APScheduler 需要一个无参的 awaitable 工厂）
async def _job_tick() -> Any:
    return await run_job_guarded(JOB_TICK, run_tick)


async def _job_event() -> Any:
    return await run_job_guarded(JOB_EVENT, run_event_check)


async def _job_dividend() -> Any:
    return await run_job_guarded(JOB_DIVIDEND, run_dividend_task)


async def _job_loan() -> Any:
    return await run_job_guarded(JOB_LOAN, run_loan_task)


async def _job_health() -> Any:
    return await run_job_guarded(JOB_HEALTH, run_health_probe)


async def _job_presence() -> Any:
    """在线状态巡检（断线冻结/重连解冻）。

    放在调度器而不是 ws 端点里：断线事件本身不可靠（手机直接杀 App 不会发关闭帧），
    必须靠**定期扫描**才能发现「某人已经 30 秒没连上了」。
    """
    from app.ws.manager import sweep_offline_presence

    return await run_job_guarded(JOB_PRESENCE, sweep_offline_presence)


async def _job_channel_tick() -> Any:
    """推进所有 running 的 Mode B / Mode C 频道行情（并广播给各自频道）。

    惰性导入：channel_tick_task → channel_engine → broadcast → ws.manager，
    放到模块级导入会把 scheduler 也拖进这条链，増加启动期的依赖缠绕风险。
    """
    from app.tasks.channel_tick_task import run_channel_tick

    return await run_job_guarded(JOB_CHANNEL_TICK, run_channel_tick)


async def _job_cleanup() -> Any:
    """ticks 表保留策略：删掉超过保留期的行情 tick。

    惰性导入（与其他 DB 类任务同一做法）：cleanup_task 会 import models，
    放到模块级会让「只想要调度器」的场景也被迫加载整套 ORM。
    """
    from app.tasks.cleanup_task import run_tick_cleanup

    return await run_job_guarded(JOB_CLEANUP, run_tick_cleanup)


async def _job_strategy() -> Any:
    """跑一遍所有 running 的 AI 策略（计费 + 分析 + 自动下单）。

    惰性导入：strategy_task → strategy_runner → trade/position（一大片），
    模块级导入会把调度器也拖进这条依赖链（与 _job_channel_tick 同理）。
    """
    from app.tasks.strategy_task import run_strategy_task

    return await run_job_guarded(JOB_STRATEGY, run_strategy_task)


# ===========================================================================
# 任务注册
# ===========================================================================
def register_jobs(scheduler: Optional[AsyncIOScheduler] = None) -> AsyncIOScheduler:
    """把 8 个任务注册到调度器（可重复调用，replace_existing=True）。

    :return: 完成注册的调度器
    """
    target = scheduler or get_scheduler()

    target.add_job(
        _job_tick,
        trigger=IntervalTrigger(seconds=TICK_INTERVAL_MS / 1000),
        id=JOB_TICK,
        name=f"行情 tick（{TICK_INTERVAL_MS}ms）",
        # 500ms 的任务宽限只给 1 秒：迟太多就直接跳过这一帧，避免行情越积越滞后
        misfire_grace_time=1,
        replace_existing=True,
    )

    target.add_job(
        _job_event,
        trigger=IntervalTrigger(seconds=EVENT_CHECK_INTERVAL_S),
        id=JOB_EVENT,
        name=f"事件检查（{EVENT_CHECK_INTERVAL_S}s）",
        misfire_grace_time=30,
        replace_existing=True,
    )

    target.add_job(
        _job_dividend,
        trigger=IntervalTrigger(seconds=DIVIDEND_CHECK_INTERVAL_S),
        id=JOB_DIVIDEND,
        name=f"分红发放（{DIVIDEND_CHECK_INTERVAL_S}s）",
        misfire_grace_time=60,
        replace_existing=True,
    )

    target.add_job(
        _job_loan,
        trigger=IntervalTrigger(seconds=LOAN_TICK_INTERVAL_S),
        id=JOB_LOAN,
        name=f"贷款计息与逾期（{LOAN_TICK_INTERVAL_S}s）",
        misfire_grace_time=10,
        replace_existing=True,
    )

    # 恢复检测探针：定期问「DB / Redis 回来了吗」。
    # 没有它的话，依赖恢复后系统会永远停在降级状态（因为热路径已经不发起连接了）。
    target.add_job(
        _job_health,
        trigger=IntervalTrigger(seconds=HEALTH_PROBE_INTERVAL_S),
        id=JOB_HEALTH,
        name=f"依赖恢复探针（{HEALTH_PROBE_INTERVAL_S}s）",
        misfire_grace_time=10,
        replace_existing=True,
    )

    # 在线状态巡检：断线超时的玩家冻结资金，重连的解冻（设计文档 11.6）
    target.add_job(
        _job_presence,
        trigger=IntervalTrigger(seconds=PRESENCE_SWEEP_INTERVAL_S),
        id=JOB_PRESENCE,
        name=f"在线状态巡检（{PRESENCE_SWEEP_INTERVAL_S}s）",
        misfire_grace_time=10,
        replace_existing=True,
    )

    # 频道行情推进（Mode B / Mode C）：与 Mode A tick 同频
    target.add_job(
        _job_channel_tick,
        trigger=IntervalTrigger(seconds=TICK_INTERVAL_MS / 1000),
        id=JOB_CHANNEL_TICK,
        name=f"频道行情 tick（{TICK_INTERVAL_MS}ms）",
        misfire_grace_time=1,
        replace_existing=True,
    )

    # ticks 表保留策略：删过期行情（默认 1 小时一次）。
    #
    # ★ 宽限给了 10 分钟（而不是其它任务的几十秒）：
    #   本任务允许「晚一点跑」，但**不该被跳过** —— 每跳过一次就少清一轮。
    #   它没有实时性要求（保留期是 48 小时量级），宽容一点更安全。
    target.add_job(
        _job_cleanup,
        trigger=IntervalTrigger(seconds=CLEANUP_INTERVAL_S),
        id=JOB_CLEANUP,
        name=f"ticks 表清理（{CLEANUP_INTERVAL_S}s）",
        misfire_grace_time=600,
        replace_existing=True,
    )

    # AI 量化策略：每 60 秒分析一次（★ 周期即计费口径，见 JOB_STRATEGY 的说明）。
    #
    # ★ 宽限给 30 秒（与其他 60s 任务一致）：迟太多就跳过这一轮。
    #   ⚠️ 但要注意：coalesce=True 已经炸掉了“补跑多轮”的可能，
    #      否则一次卡顿恢复会连续扣好几次算力。
    target.add_job(
        _job_strategy,
        trigger=IntervalTrigger(seconds=STRATEGY_INTERVAL_S),
        id=JOB_STRATEGY,
        name=f"AI 策略分析（{STRATEGY_INTERVAL_S}s）",
        misfire_grace_time=30,
        replace_existing=True,
    )

    # 用**实际注册数**而不是写死的数字：
    #   写死的话，以后加/删任务时这句日志会静默说谎（说 7 个而其实有 8 个），
    #   而它正是排查“任务到底挂上没有”时第一眼看的东西。
    job_count = len(target.get_jobs())
    logger.info(
        "已注册 %d 个后台任务：tick %dms / channel_tick %dms / event %ds / "
        "dividend %ds / loan %ds / health %ds / presence %ds / cleanup %ds",
        job_count,
        TICK_INTERVAL_MS,
        TICK_INTERVAL_MS,
        EVENT_CHECK_INTERVAL_S,
        DIVIDEND_CHECK_INTERVAL_S,
        LOAN_TICK_INTERVAL_S,
        HEALTH_PROBE_INTERVAL_S,
        PRESENCE_SWEEP_INTERVAL_S,
        CLEANUP_INTERVAL_S,
    )
    return target


# ===========================================================================
# 启停
# ===========================================================================
def start_scheduler() -> AsyncIOScheduler:
    """启动调度器（幂等：已在运行则直接返回）。

    必须在**事件循环内**调用（AsyncIOScheduler 需要绑定当前 loop）。
    """
    scheduler = get_scheduler()

    if not scheduler.get_jobs():
        register_jobs(scheduler)

    if not scheduler.running:
        scheduler.start()
        logger.info("调度器已启动，共 %d 个任务", len(scheduler.get_jobs()))
    else:
        logger.debug("调度器已在运行，跳过重复启动")

    return scheduler


async def stop_scheduler(wait: bool = False) -> None:
    """停止调度器。

    :param wait: 是否等待正在执行的任务结束（默认不等待，保证关闭过程迅速）

    即使调度器当前异常也会尽力关闭，不会因为关闭失败阻塞应用退出。
    """
    global _scheduler
    if _scheduler is None:
        return
    try:
        if _scheduler.running:
            # APScheduler 3.x 的 shutdown 是同步方法；这里直接调用，
            # AsyncIOScheduler 内部只负责取消定时器，不会阻塞事件循环
            _scheduler.shutdown(wait=wait)
            logger.info("调度器已停止")
    except Exception as exc:  # noqa: BLE001 - 关闭阶段不应抛异常打断退出流程
        logger.error("停止调度器失败: %s", exc)
    finally:
        _scheduler = None


@asynccontextmanager
async def scheduler_lifespan() -> AsyncIterator[AsyncIOScheduler]:
    """FastAPI lifespan 集成入口。

    用法::

        @asynccontextmanager
        async def lifespan(app: FastAPI):
            async with scheduler_lifespan():
                yield
    """
    scheduler = start_scheduler()
    try:
        yield scheduler
    finally:
        await stop_scheduler()


# ===========================================================================
# 健康检查
# ===========================================================================
def scheduler_health() -> Dict[str, Any]:
    """返回调度器与各任务的运行状态（供 /health 或导演控制台展示）。"""
    scheduler = _scheduler
    jobs: List[Dict[str, Any]] = []

    if scheduler is not None:
        for job in scheduler.get_jobs():
            jobs.append(_describe_job(job))

    return {
        "running": bool(scheduler is not None and scheduler.running),
        "job_count": len(jobs),
        "jobs": jobs,
        "stats": {
            name: {
                "runs": stat.runs,
                "failures": stat.failures,
                "last_duration_ms": stat.last_duration_ms,
                "last_error": stat.last_error,
            }
            for name, stat in _stats.items()
        },
    }


def _describe_job(job: Job) -> Dict[str, Any]:
    """把 APScheduler 的 Job 转成可 JSON 序列化的描述。"""
    next_run = getattr(job, "next_run_time", None)
    return {
        "id": job.id,
        "name": job.name,
        "next_run_time": next_run.isoformat() if next_run is not None else None,
    }

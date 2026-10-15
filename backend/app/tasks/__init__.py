# 文件路径: backend/app/tasks/__init__.py
# 用途: 后台任务包出口 —— 集中导出 8 类任务、调度器接口与统计对象，
#       让外部只需 `from app.tasks import ...` 而不必关心内部文件布局。
#
# 任务一览
# ------------------------------------------------------------------
#   tick_task.run_tick()                500ms  行情推进 + 限价单撮合 + 爆仓巡检 + 采样落库 + 广播
#   channel_tick_task.run_channel_tick() 500ms  推进所有 running 的 Mode B / Mode C 频道行情
#   event_task.run_event_check()        60s    事件调度（小测/月考/期末/适应性/黑天鹅）+ 新闻
#   dividend_task.run_dividend_task()   300s   班级分红（5 分钟）与体育分红（10 分钟）
#   loan_task.run_loan_task()           30s    贷款计息（逾期扫描按小时节流）
#   health_task.run_health_probe()      30s    依赖恢复探针（熔断开启时主动探测 DB/Redis）
#   ws.manager.sweep_offline_presence   15s    在线状态巡检（断线冻结资金 / 重连解冻）
#   cleanup_task.run_tick_cleanup()     3600s  ticks 表保留策略（删过期行情，防库爆）
#
# 降级保护
# ------------------------------------------------------------------
#   DB 与 Redis 的全部访问都经 core/db_guard.py / core/redis_guard.py：
#   快速失败（2s 硬超时）+ 熔断（30s 内零开销跳过）+ 日志降噪（只在状态变化时告警）。
#   热路径（tick）传 allow_probe=False，探针交给 health_task，因此 tick 永不被探针拖慢。
#
# 调度器
# ------------------------------------------------------------------
#   start_scheduler() / await stop_scheduler()   手动启停
#   scheduler_lifespan()                         FastAPI lifespan 集成（推荐）

from __future__ import annotations

from app.tasks.channel_tick_task import ChannelTickStats, reset_channel_tick_state, run_channel_tick
from app.tasks.cleanup_task import (
    CleanupStats,
    count_expired_ticks,
    reset_cleanup_counters,
    run_tick_cleanup,
    total_deleted_since_start,
)
from app.tasks.dividend_task import (
    CLASS_INTERVAL_S,
    PE_INTERVAL_S,
    DividendTaskStats,
    reset_dividend_state,
    run_dividend_task,
)
from app.tasks.event_task import EventOutcome, reset_event_state, run_event_check
from app.tasks.health_task import HEALTH_PROBE_INTERVAL_S, HealthProbeStats, run_health_probe
from app.tasks.loan_task import (
    OVERDUE_CHECK_INTERVAL_S,
    LoanInterestSummary,
    LoanTaskStats,
    calculate_interest,
    reset_loan_state,
    run_loan_interest,
    run_loan_task,
    run_overdue_check,
)
from app.tasks.scheduler import (
    CLEANUP_INTERVAL_S,
    DIVIDEND_CHECK_INTERVAL_S,
    EVENT_CHECK_INTERVAL_S,
    JOB_CHANNEL_TICK,
    JOB_CLEANUP,
    JOB_DIVIDEND,
    JOB_EVENT,
    JOB_HEALTH,
    JOB_LOAN,
    JOB_PRESENCE,
    JOB_TICK,
    LOAN_TICK_INTERVAL_S,
    PRESENCE_SWEEP_INTERVAL_S,
    get_scheduler,
    register_jobs,
    reset_scheduler,
    scheduler_health,
    scheduler_lifespan,
    start_scheduler,
    stop_scheduler,
)
from app.tasks.tick_task import (
    TICK_DB_SAMPLE_EVERY,
    TickStats,
    get_mode_a_engine,
    match_limit_orders,
    reset_mode_a_engine,
    run_tick,
    scan_liquidations,
)

__all__ = [
    # ---- 调度器 ----
    "start_scheduler",
    "stop_scheduler",
    "scheduler_lifespan",
    "scheduler_health",
    "register_jobs",
    "get_scheduler",
    "reset_scheduler",
    "JOB_TICK",
    "JOB_CHANNEL_TICK",
    "JOB_CLEANUP",
    "JOB_EVENT",
    "JOB_DIVIDEND",
    "JOB_LOAN",
    "JOB_HEALTH",
    "JOB_PRESENCE",
    "EVENT_CHECK_INTERVAL_S",
    "DIVIDEND_CHECK_INTERVAL_S",
    "LOAN_TICK_INTERVAL_S",
    "PRESENCE_SWEEP_INTERVAL_S",
    "CLEANUP_INTERVAL_S",
    # ---- 恢复探针任务 ----
    "run_health_probe",
    "HealthProbeStats",
    "HEALTH_PROBE_INTERVAL_S",
    # ---- tick 任务 ----
    "run_tick",
    "TickStats",
    "match_limit_orders",
    "scan_liquidations",
    "get_mode_a_engine",
    "reset_mode_a_engine",
    "TICK_DB_SAMPLE_EVERY",
    # ---- 频道行情任务（Mode B / C）----
    "run_channel_tick",
    "ChannelTickStats",
    "reset_channel_tick_state",
    # ---- 事件任务 ----
    "run_event_check",
    "EventOutcome",
    "reset_event_state",
    # ---- 分红任务 ----
    "run_dividend_task",
    "DividendTaskStats",
    "reset_dividend_state",
    "CLASS_INTERVAL_S",
    "PE_INTERVAL_S",
    # ---- 贷款任务 ----
    "run_loan_task",
    "run_loan_interest",
    "run_overdue_check",
    "calculate_interest",
    "LoanTaskStats",
    "LoanInterestSummary",
    "reset_loan_state",
    "OVERDUE_CHECK_INTERVAL_S",
    # ---- ticks 表清理任务 ----
    "run_tick_cleanup",
    "CleanupStats",
    "count_expired_ticks",
    "total_deleted_since_start",
    "reset_cleanup_counters",
]

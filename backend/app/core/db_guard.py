# 文件路径: backend/app/core/db_guard.py
# 用途: 数据库任务守卫 —— 让所有「依赖 DB 的定时任务」具备**快速失败 + 熔断 + 日志降噪**能力。
#
# 为什么需要这个模块（真实故障复盘）
# ------------------------------------------------------------------
# 本地无 PostgreSQL 启动 uvicorn 后观察到：tick 任务的「限价单撮合」在查库时长时间阻塞，
# 一个 tick 迟迟不结束，APScheduler 的 max_instances=1 生效，后续 tick 全被 skip，
# 日志被 maximum number of running instances reached 刷屏。
#
# 实测（asyncpg 连一个丢包的黑洞地址，即 SYN 收不到 RST 的情形）：
#   · 默认配置            → 21.0s 才抛 OSError(WinError 121)
#   · connect_args timeout → 2.0s 即抛 TimeoutError
#   · sessionmaker 路径    → 与上面一致（任务走的正是这条路径）
# 也就是说「连不上」时默认要等 21s（asyncpg 默认 connect timeout 更慷慨，可达 60s），
# 远超 tick 间隔 500ms，必然导致任务堆积。
#
# 三层防护（实现已抽到 core/circuit.py，与 redis_guard 共用）
# ------------------------------------------------------------------
# 1) **快速失败**：run_db_task() 用 asyncio.wait_for 给每个 DB 步骤兜一个硬超时
#    （默认 2s）。实测确认 wait_for 能取消挂起的 asyncpg 连接，且连接池不会因此损坏。
#    另在 core/database.py 给引擎加了 connect_args timeout —— 让 asyncpg **自己**
#    快速失败（21s → 2s），比靠外部取消更干净。
# 2) **熔断**：一旦判定 DB 不可用，后续调用**直接返回兜底值、不再发起连接**，
#    冷却期（默认 30s）结束后才放行一次探针。这才是「每个 tick 都卡 2 秒」的解药。
# 3) **日志降噪**：状态只在**变化时**打一条（down 时 WARNING、恢复时 INFO），
#    故障持续期间仅 DEBUG，另每 5 分钟补一条 WARNING 提醒。
#
# 注意：Redis 侧有同样的隐患（实测每次操作 4.1s），由 core/redis_guard.py 处理。

from __future__ import annotations

import logging
from typing import Any, Awaitable, Callable, Dict, Optional, TypeVar

from app.core.circuit import (
    BreakerState,
    CircuitBreaker,
    is_connectivity_error,  # noqa: F401 - 对外转出，供调用方判别异常性质
)
from app.core.config import get_settings

logger = logging.getLogger(__name__)

__all__ = [
    "BreakerState",
    "db_guard_snapshot",
    "reset_db_guard",
    "mark_db_available",
    "mark_db_unavailable",
    "db_tasks_enabled",
    "db_available_now",
    "is_connectivity_error",
    "run_db_task",
    "probe_db",
    "UNAVAILABLE_LOG_MARKER",
    "RECOVERED_LOG_MARKER",
]

T = TypeVar("T")

# 对外保留的日志标记（测试与告警按它过滤）。
# circuit.CircuitBreaker 用 f"{dependency}不可用" 生成，因此下面两个常量
# 恰好是生成文案的前缀，用 `in message` 匹配即可。
UNAVAILABLE_LOG_MARKER: str = "数据库不可用"
RECOVERED_LOG_MARKER: str = "数据库已恢复"


# ===========================================================================
# 熔断器实例
# ===========================================================================
def _settings():
    """每次读取配置（而不是模块级缓存），以便测试用 monkeypatch 改开关。"""
    return get_settings()


def _task_timeout() -> float:
    """单个 DB 任务的硬超时（秒）。"""
    return float(getattr(_settings(), "DB_TASK_TIMEOUT_S", 2.0))


def _cooldown() -> float:
    """熔断冷却期（秒）：不可用状态下多久放行一次探针。"""
    return float(getattr(_settings(), "DB_RETRY_COOLDOWN_S", 30.0))


def _probe_timeout() -> float:
    """探针专用短超时（秒）。"""
    return float(getattr(_settings(), "DB_PROBE_TIMEOUT_S", 0.5))


_breaker = CircuitBreaker(
    dependency="数据库",
    logger=logger,
    timeout_getter=_task_timeout,
    cooldown_getter=_cooldown,
    probe_timeout_getter=_probe_timeout,
    enabled_getter=lambda: bool(getattr(_settings(), "ENABLE_DB_TASKS", True)),
)


# ===========================================================================
# 开关与状态查询
# ===========================================================================
def db_tasks_enabled() -> bool:
    """DB 任务总开关（settings.ENABLE_DB_TASKS）。"""
    return _breaker.enabled()


def db_available_now() -> bool:
    """当前是否应尝试访问 DB（供调用方在发起前预判，避免无谓开销）。"""
    return _breaker.usable()


def mark_db_available(reason: str = "") -> None:
    """标记 DB 可用。仅在**从不可用恢复**时打一条 INFO。"""
    _breaker.mark_success(reason)


def mark_db_unavailable(exc: BaseException) -> None:
    """标记 DB 不可用（日志只打「变化」，不刷屏）。"""
    _breaker.mark_unavailable(exc)


def reset_db_guard() -> None:
    """重置守卫状态（测试用，或运维手动恢复）。"""
    _breaker.reset()


def db_guard_snapshot() -> Dict[str, Any]:
    """导出守卫状态，供 /health 展示。"""
    return _breaker.snapshot()


# ===========================================================================
# 任务包装器
# ===========================================================================
async def run_db_task(
    op: Callable[[], Awaitable[T]],
    *,
    label: str,
    timeout: Optional[float] = None,
    fallback: Optional[T] = None,
    allow_probe: bool = True,
) -> Optional[T]:
    """在「快速失败 + 熔断」保护下执行一个 DB 任务。

    :param op:       零参可调用对象，调用后返回 awaitable（**延迟创建协程**，
                     这样被熔断跳过时不会产生 "coroutine was never awaited" 警告）
    :param label:    任务名，用于日志定位（如 "tick.match_orders"）
    :param timeout:  硬超时（秒）；None 取 settings.DB_TASK_TIMEOUT_S（默认 2s）
    :param fallback: 被跳过或失败时的兜底返回值
    :param allow_probe: 是否允许本调用充当恢复探针。
                      **每 500ms 的 tick 必须传 False** —— 探针不能占用 tick 预算，
                      恢复检测交给 tasks/health_task.py 的专用探针。
    :return: 任务结果，或 fallback

    详细行为矩阵见 core/circuit.CircuitBreaker.run 的 docstring。
    """
    return await _breaker.run(op, label=label, timeout=timeout, fallback=fallback, allow_probe=allow_probe)


async def probe_db() -> bool:
    """主动探测数据库是否恢复（供 tasks/health_task.py 调用）。

    :return: True 表示已恢复（熔断已解除）；False 表示仍不可用（或本来就没开熔断）

    健康时不做任何 IO（幂等、零开销）。
    """
    if not db_tasks_enabled():
        return False
    return await _breaker.probe(_check_db_alive, label="health-probe.db")


async def _check_db_alive() -> None:
    """最便宜的存活检查：SELECT 1。失败时抛异常。"""
    from app.core.database import engine
    from sqlalchemy import text as _text

    async with engine.connect() as conn:
        await conn.execute(_text("SELECT 1"))

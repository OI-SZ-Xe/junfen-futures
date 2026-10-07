# 文件路径: backend/app/core/redis_guard.py
# 用途: Redis 任务守卫 —— 与 db_guard 同构，保护「写行情 / 写 K 线 / 读缓存」等 Redis 操作。
#
# 为什么 Redis 也需要守卫（实测数据）
# ------------------------------------------------------------------
# 修 DB 卡死问题时量到：Redis 有**完全相同**的隐患，而且更关键 ——
# tick 第 2 步（写最新价 + 追加 K 线）是行情主路径，
# 它不在 db_guard 的保护范围内。实测本机未启动 Redis 时：
#     hset           4.108s
#     ping           4.104s
#     pipeline(4条)  4.095s
# 原因是 redis-py 默认对连接错误做重试 + 指数退避。
# 于是每 tick 白等 4 秒 → 与 DB 问题一样会触发 APScheduler 的 max_instances=1 保护、
# 日志被 skip 刷屏。
#
# 修复分两层：
#   1) core/redis.py 给客户端加 socket_connect_timeout + socket_timeout 并**关闭重试**，
#      单次失败从 4.1s 降到 2.0s（实测）。
#   2) 本模块的熔断：首次失败后，后续调用**零开销跳过**（cooling 默认 30s）。
#      2.0s 仍远超 500ms 的 tick 间隔，所以熔断才是关键。
#
# 【降级后行情还准吗】
#   准。market.update_prices() 是**先更新内存镜像、再写 Redis**，
#   所以 Redis 挂掉时：进程内价格照常演变、撮合/盈亏/爆仓判断全部正常，
#   只是「K 线持久化」与「跨进程/前端读取」暂停，Redis 恢复后自动继续。
#   这正是我们想要的降级：游戏可玩性优先，持久化其次。

from __future__ import annotations

import logging
from typing import Any, Awaitable, Callable, Dict, Optional, TypeVar

from app.core.circuit import CircuitBreaker
from app.core.config import get_settings

logger = logging.getLogger(__name__)

__all__ = [
    "redis_guard_snapshot",
    "reset_redis_guard",
    "mark_redis_available",
    "mark_redis_unavailable",
    "redis_available_now",
    "run_redis_task",
    "probe_redis",
    "REDIS_UNAVAILABLE_LOG_MARKER",
    "REDIS_RECOVERED_LOG_MARKER",
]

T = TypeVar("T")

REDIS_UNAVAILABLE_LOG_MARKER: str = "Redis 不可用"
REDIS_RECOVERED_LOG_MARKER: str = "Redis 已恢复"


def _settings():
    return get_settings()


def _task_timeout() -> float:
    """单个 Redis 操作的硬超时（秒）。"""
    return float(getattr(_settings(), "REDIS_TASK_TIMEOUT_S", 2.0))


def _cooldown() -> float:
    """熔断冷却期（秒）。"""
    return float(getattr(_settings(), "REDIS_RETRY_COOLDOWN_S", 30.0))


def _probe_timeout() -> float:
    """探针专用短超时（秒）。"""
    return float(getattr(_settings(), "REDIS_PROBE_TIMEOUT_S", 0.5))


_breaker = CircuitBreaker(
    dependency="Redis",
    # marker_prefix 带空格 → 告警文案为 "Redis 不可用…" / "Redis 已恢复…"，
    # 与下面导出的常量完全一致（供测试与告警按关键词过滤）。
    marker_prefix="Redis ",
    logger=logger,
    timeout_getter=_task_timeout,
    cooldown_getter=_cooldown,
    probe_timeout_getter=_probe_timeout,
    # Redis 是行情主路径的必需依赖，没有「主动关闭」开关（DB 才有 ENABLE_DB_TASKS）
    enabled_getter=lambda: True,
)


def redis_available_now() -> bool:
    """当前是否应尝试访问 Redis。"""
    return _breaker.usable()


def mark_redis_available(reason: str = "") -> None:
    """标记 Redis 可用（仅从不可用恢复时打 INFO）。"""
    _breaker.mark_success(reason)


def mark_redis_unavailable(exc: BaseException) -> None:
    """标记 Redis 不可用（仅状态变化时打 WARNING）。"""
    _breaker.mark_unavailable(exc)


def reset_redis_guard() -> None:
    """重置守卫状态（测试用）。"""
    _breaker.reset()


def redis_guard_snapshot() -> Dict[str, Any]:
    """导出守卫状态，供 /health 展示。"""
    return _breaker.snapshot()


async def run_redis_task(
    op: Callable[[], Awaitable[T]],
    *,
    label: str,
    timeout: Optional[float] = None,
    fallback: Optional[T] = None,
    allow_probe: bool = True,
) -> Optional[T]:
    """在「快速失败 + 熔断」保护下执行一个 Redis 操作。

    :param op:       零参可调用对象，调用后返回 awaitable（延迟创建协程）
    :param label:    任务名，用于日志定位（如 "market.write_prices"）
    :param timeout:  硬超时（秒）；None 取 settings.REDIS_TASK_TIMEOUT_S（默认 2s）
    :param fallback: 被跳过或失败时的兜底返回值
    :param allow_probe: 是否允许充当恢复探针。
                      market 的所有写入都在 tick 热路径上，**一律传 False**。

    行为矩阵与 run_db_task 完全一致（见 core/circuit.py）。
    """
    return await _breaker.run(op, label=label, timeout=timeout, fallback=fallback, allow_probe=allow_probe)


async def probe_redis() -> bool:
    """主动探测 Redis 是否恢复（供 tasks/health_task.py 调用）。

    :return: True 表示已恢复；False 表示仍不可用

    健康时不做任何 IO。
    """
    return await _breaker.probe(_check_redis_alive, label="health-probe.redis")


async def _check_redis_alive() -> None:
    """最便宜的存活检查：PING。失败时抛异常。"""
    from app.core.redis import get_redis_client

    await get_redis_client().ping()

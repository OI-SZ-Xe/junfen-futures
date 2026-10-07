# 文件路径: backend/app/tasks/health_task.py
# 用途: 恢复检测探针任务 —— 在依赖被熔断后，主动周期性探测它是否恢复。
#
# 为什么必须有这个任务
# ------------------------------------------------------------------
# 熔断的设计是：一旦判定 DB/Redis 不可用，**热路径（每 500ms 的 tick）就不再发起任何连接**，
# 这是解决 tick 被卡死的关键。但由此产生一个新问题：
#   如果没人去问「你回来了吗」，那么依赖即使恢复了，系统也会永远停在降级状态。
# 因此需要一位「专门的问询者」：
#   · 它只在熔断开启时真的做 IO（健康时零开销，直接返回）
#   · 用 PING / SELECT 1 这种最便宜的检查
#   · 带**短超时**（默认 0.5s），不会拖住调度器
#   · 它跑在独立 job 上（默认 30s 一次），**不占用 tick 的预算**
#
# 这也解释了为什么 tick 里的 DB/Redis 调用都传了 allow_probe=False：
#   探针的 2s 级等待若落在 500ms 的 tick 里，会造成一批 tick 被 APScheduler 跳过
#   （真实复现中正是如此：每 30s 涌现一批 maximum number of running instances 告警）。
#
# 与 main.py 启动探活的关系
#   启动时探活一次 → 决定初始状态；运行期间由本任务负责持续探测。

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Dict, List

from app.core.config import get_settings
from app.core.db_guard import db_available_now, probe_db
from app.core.redis_guard import probe_redis, redis_available_now

logger = logging.getLogger(__name__)

settings = get_settings()

__all__ = [
    "HEALTH_PROBE_INTERVAL_S",
    "HealthProbeStats",
    "run_health_probe",
]

# 探针调度间隔（秒）
HEALTH_PROBE_INTERVAL_S: int = settings.HEALTH_PROBE_INTERVAL_S


@dataclass
class HealthProbeStats:
    """一次恢复探测的结果。"""

    db_checked: bool = False          # 是否真的探测了 DB（熔断开启时才会）
    db_recovered: bool = False        # DB 是否已恢复
    redis_checked: bool = False
    redis_recovered: bool = False
    errors: List[str] = field(default_factory=list)

    @property
    def did_anything(self) -> bool:
        """本次是否做了实际探测（便于日志降噪：健康时完全静默）。"""
        return self.db_checked or self.redis_checked

    def as_dict(self) -> Dict[str, Any]:
        return {
            "db_checked": self.db_checked,
            "db_recovered": self.db_recovered,
            "redis_checked": self.redis_checked,
            "redis_recovered": self.redis_recovered,
            "errors": list(self.errors),
        }


async def run_health_probe() -> HealthProbeStats:
    """周期性地探测被熔断的依赖是否恢复（由调度器每 HEALTH_PROBE_INTERVAL_S 调用一次）。

    :return: HealthProbeStats

    本函数**永不抛异常**：单个依赖探测失败不影响另一个，也不会中断调度器。
    健康时零开销（两个 available_now() 都是 True，直接返回）。
    """
    stats = HealthProbeStats()

    # ---- 数据库 ----
    if not db_available_now():
        stats.db_checked = True
        try:
            stats.db_recovered = await probe_db()
        except Exception as exc:  # noqa: BLE001 - 非连接类异常（探针自身不该抛）
            logger.error("数据库探针异常: %s", exc)
            stats.errors.append("db")
        if stats.db_recovered:
            logger.info("数据库探针成功：熔断解除，DB 任务恢复")

    # ---- Redis ----
    if not redis_available_now():
        stats.redis_checked = True
        try:
            stats.redis_recovered = await probe_redis()
        except Exception as exc:  # noqa: BLE001
            logger.error("Redis 探针异常: %s", exc)
            stats.errors.append("redis")
        if stats.redis_recovered:
            logger.info("Redis 探针成功：熔断解除，行情写入恢复")

    return stats

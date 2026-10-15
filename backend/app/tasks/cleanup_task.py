# 文件路径: backend/app/tasks/cleanup_task.py
# 用途: ticks 表保留策略 —— 定期删除过期行情 tick（防止数据库无上限增长）。
#
# 为什么需要这个任务
# ------------------------------------------------------------------
#   `ticks` 是**全系统写入最频繁的表**（见 models/tick.py 的文件头），
#   而且它**只写不读**：当前没有任何代码读取这张表（K 线走 Redis）。
#   没有保留期的话它只会一直涨到把磁盘写满。
#
# ★★ 先把数量级算清楚（避免用错误的前提做决策）
#   `TICK_DB_SAMPLE_EVERY = 10` —— 每 10 个 tick 才落一组、一组 11 行：
#     · 写入速率 ≈ **2.2 行/秒**（**不是** 22 行/秒）
#     · 一天 ≈ **19 万行**（不是 130 万）
#     · 30 天 ≈ **570 万行**，单行约 100 字节（含索引）→ 一个月约 **570 MB**
#   ⇒ 结论：**会**涨，但比"每 500ms 写 11 行"的直觉慢 10 倍。
#     保留期仍是必要的（免费层 5GB + 备份体积，且表越大越拖慢后续迁移），
#     只是不必过度紧张。48 小时保留 ≈ **40 MB** 稳态占用。
#
# 【K 线为什么不受影响】（本任务最关键的安全性论证）
#   · 前端图表的 K 线来自 **Redis**（`services/market.py` 的
#     `append_tick_to_kline` → `RedisKeys.market_kline`，LTRIM 保留 1500 根）；
#   · 读取走 `get_kline()`，**只读 Redis，不回查 ticks 表**（已逐行核对）；
#   · 全仓搜索 `Tick` 模型的引用：只有本目录的写入方（tick_task）、
#     `scripts/reset_channel_data.py` 的删除方、以及模型/迁移定义 —— **零读取方**。
#   ⇒ 删 ticks 不会让任何图表变空、任何接口变慢。这一条在
#     `tests/test_cleanup.py` 里有断言钉住（防止将来有人把 K 线改成读库）。
#
# 【分批删除：为什么不是一条 DELETE 搞定】
#   一次 `DELETE ... WHERE ts < cutoff` 在首次运行时可能命中几十万行，
#   形成**长事务**：长时间持锁（阻塞玩家下单/结算的写入）、WAL 暴涨、
#   甚至触发 Railway 的连接超时。因此按 `TICK_CLEANUP_BATCH_SIZE`（默认 1 万）
#   循环删，**每批一个独立事务**，锁持有时间降到毫秒级。
#
# 【与依赖熔断（core/circuit.py）的关系】
#   所有 DB 访问都经 `run_db_task` —— DB 不可用时本任务**安静跳过**
#   （不刷屏、不拖住调度器），恢复后自动继续。这与 tick 任务同一套保护。
#   ⚠️ 但**超时时间必须单独给**：默认 2s 是给 500ms 热路径设的，
#      而删 1 万行可能超过 2s —— 用默认值会导致「任务总是被超时掐断、
#      一行都没删掉，却看起来正常」（一种静默失效）。见 BATCH_TIMEOUT_S 的说明。

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from sqlalchemy import delete, func, select

from app.core.config import get_settings
from app.core.database import session_scope
from app.core.db_guard import db_available_now, run_db_task
from app.models.tick import Tick

logger = logging.getLogger(__name__)

settings = get_settings()

__all__ = [
    "DEFAULT_RETENTION_HOURS",
    "BATCH_TIMEOUT_S",
    "CleanupStats",
    "total_deleted_since_start",
    "reset_cleanup_counters",
    "count_expired_ticks",
    "delete_expired_batch",
    "run_tick_cleanup",
]

#: 默认保留小时数（可由 `TICK_RETENTION_HOURS` 覆盖）
DEFAULT_RETENTION_HOURS: int = settings.TICK_RETENTION_HOURS

#: 单批删除的**硬超时**（秒）。
#:
#: ★ 为什么不能沿用 `settings.DB_TASK_TIMEOUT_S`（默认 2 秒）：
#:   那个值是给 500ms 的 tick 热路径设的（宁可跳过一帧也不能堆积）。
#:   本任务是**小时级维护任务**，删 1 万行的合理预算是几十秒。
#:   用 2 秒的后果不是"少删一点"，而是**每批都在 commit 之前被取消**
#:   （`asyncio.wait_for` 取消协程 → 事务回滚 → 一行都没删），
#:   而任务仍会「正常结束」—— 这是最坏的一类静默失效。
BATCH_TIMEOUT_S: float = 30.0

#: 进程生命周期内的累计删除行数。
#:
#: ⚠️ 它是**进程内**计数器，重启即归零（与调度器统计同一性质）。
#:    持久的事实只在日志里（每条清理日志都带「累计」）。
#:    不要把它当成可对账的数字 —— 需要真实总量时以数据库为准。
_total_deleted: int = 0


@dataclass
class CleanupStats:
    """一次清理的结果。"""

    #: 本次使用的截止时间（epoch 毫秒）。`ts < cutoff` 的行会被删。
    cutoff_ms: int = 0
    #: 实际执行的批次数（含最后一批不满的）
    batches: int = 0
    #: 本次删除的行数
    deleted: int = 0
    #: 本次开始前的进程累计值（便于看「这次加了多少」）
    total_before: int = 0
    #: 本次结束后的进程累计值
    total_after: int = 0
    #: 保留期（小时）
    retention_hours: int = 0
    #: 耗时（毫秒）
    duration_ms: float = 0.0
    #: 是否因为「批次数达到上限」提前停止（说明单次没删完，下轮继续）
    hit_batch_limit: bool = False
    #: 是否因为 DB 不可用/超时被跳过（**不是错误**，是降级）
    skipped: bool = False
    #: 错误信息（DB 正常时为空）
    errors: List[str] = field(default_factory=list)

    @property
    def did_anything(self) -> bool:
        """本次是否真的删了东西（日志降噪用：没删就不打 INFO）。"""
        return self.deleted > 0

    def as_dict(self) -> Dict[str, Any]:
        return {
            "cutoff_ms": self.cutoff_ms,
            "batches": self.batches,
            "deleted": self.deleted,
            "total_before": self.total_before,
            "total_after": self.total_after,
            "retention_hours": self.retention_hours,
            "duration_ms": self.duration_ms,
            "hit_batch_limit": self.hit_batch_limit,
            "skipped": self.skipped,
            "errors": list(self.errors),
        }

    def describe(self) -> str:
        """一行中文摘要（日志与脚本输出共用，避免两处各写一套口径）。"""
        if self.skipped:
            return "ticks 清理：已跳过（数据库不可用）"
        extra = "，已达单次批数上限（下轮继续）" if self.hit_batch_limit else ""
        return (
            f"ticks 清理：本次删除 {self.deleted} 行（{self.batches} 批，"
            f"保留 {self.retention_hours}h）"
            f"，累计 {self.total_after} 行，耗时 {self.duration_ms:.0f}ms{extra}"
        )


def total_deleted_since_start() -> int:
    """本进程自启动以来累计删除的 ticks 行数。"""
    return _total_deleted


def reset_cleanup_counters() -> None:
    """重置进程内累计计数器（测试用）。"""
    global _total_deleted
    _total_deleted = 0


def _retention_hours(override: Optional[int] = None) -> int:
    """取保留小时数（override 优先，便于脚本的 `--hours` 与测试注入）。"""
    if override is not None:
        return max(1, int(override))
    return max(1, int(getattr(settings, "TICK_RETENTION_HOURS", DEFAULT_RETENTION_HOURS)))


def _batch_size(override: Optional[int] = None) -> int:
    if override is not None:
        return max(1, int(override))
    return max(1, int(getattr(settings, "TICK_CLEANUP_BATCH_SIZE", 10000)))


def _max_batches() -> int:
    return max(1, int(getattr(settings, "TICK_CLEANUP_MAX_BATCHES", 200)))


def cutoff_ms_from(now_ms_value: int, retention_hours: int) -> int:
    """由「现在」与保留期算出截止时间戳（毫秒）。**纯函数，便于测试**。

    `ts < cutoff` 的行会被删除；恰好等于 cutoff 的保留（用它更直观：
    "保留最近 48 小时" = 删掉 48 小时之前的）。
    """
    return int(now_ms_value) - int(retention_hours) * 3600 * 1000


# ===========================================================================
# 查询 / 单批删除（都各自开事务，便于被测试单独调用）
# ===========================================================================
async def count_expired_ticks(cutoff_ms: int) -> int:
    """统计过期行数（诊断与脚本预览用）。

    :return: 过期行数；DB 不可用时返回 0（调用方需自行区分"0 行"与"没查成"）
    """

    async def _job() -> int:
        async with session_scope() as session:
            result = await session.execute(
                select(func.count()).select_from(Tick).where(Tick.ts < int(cutoff_ms))
            )
            return int(result.scalar_one() or 0)

    value = await run_db_task(
        _job, label="cleanup.count_expired", timeout=BATCH_TIMEOUT_S, fallback=None
    )
    return int(value or 0)


async def delete_expired_batch(cutoff_ms: int, batch_size: int) -> Optional[int]:
    """删除**一批**过期 tick，返回本批删除行数。

    :return: 本批删除的行数；`None` 表示本批**没有成功执行**（DB 不可用/超时/出错）。
             ⚠️ 必须区分 `None` 与 `0`：`0` 表示"查过了，没有过期行了"（正常结束），
             `None` 表示"这次压根没查成"（不能当成删完了，否则会静默漏删）。

    ★ 为什么用「子查询 + LIMIT」而不是 `DELETE ... LIMIT n`：
      · PostgreSQL **不支持** `DELETE ... LIMIT`；
      · SQLite 支持它需要编译期开关（`SQLITE_ENABLE_UPDATE_DELETE_LIMIT`），
        大多数发行版默认**没有**开。
      ⇒ `DELETE WHERE id IN (SELECT id ... ORDER BY id LIMIT n)` 在两种库上**都可用**，
        是本项目"SQLite 开发 / PG 生产"双轨要求下的正确写法。
      `ORDER BY id` 让每批确定性取最旧的若干行（PK 索引，成本低），
      也让"删到一半被打断"时下一批仍然从最旧的开始。
    """

    async def _job() -> int:
        async with session_scope() as session:
            ids = (
                select(Tick.id)
                .where(Tick.ts < int(cutoff_ms))
                .order_by(Tick.id)
                .limit(int(batch_size))
            )
            result = await session.execute(delete(Tick).where(Tick.id.in_(ids)))
            # rowcount 是本次 DELETE 影响的行数。
            # ⚠️ 某些驱动会返回 -1（"未知"）。那种情况下不能猜，按"未成功"处理。
            count = result.rowcount
            if count is None or int(count) < 0:
                raise RuntimeError("驱动未返回 rowcount，无法确认删除结果")
            return int(count)

    value = await run_db_task(
        _job, label="cleanup.delete_batch", timeout=BATCH_TIMEOUT_S, fallback=None
    )
    return None if value is None else int(value)


# ===========================================================================
# 主入口
# ===========================================================================
async def run_tick_cleanup(
    *,
    retention_hours: Optional[int] = None,
    batch_size: Optional[int] = None,
    max_batches: Optional[int] = None,
    now_ms_value: Optional[int] = None,
) -> CleanupStats:
    """清理过期的行情 tick（由调度器每小时调用一次）。

    :param retention_hours: 覆盖保留期（默认取 `settings.TICK_RETENTION_HOURS`）
    :param batch_size:      覆盖单批行数（默认取 `settings.TICK_CLEANUP_BATCH_SIZE`）
    :param max_batches:     覆盖单次批数上限（默认取 `settings.TICK_CLEANUP_MAX_BATCHES`）
    :param now_ms_value:    覆盖"现在"（**便于测试**；不传取系统时钟）
    :return: CleanupStats

    ★ 本函数**永不抛异常**（与其他 task 一致）：清理失败绝不能拖停调度器。
    ★ 幂等：删的是 `ts < cutoff` 的行，重复执行只是多跑几次空批。
    """
    global _total_deleted

    started = time.perf_counter()
    hours = _retention_hours(retention_hours)
    batch = _batch_size(batch_size)
    limit_batches = _max_batches() if max_batches is None else max(1, int(max_batches))

    if now_ms_value is None:
        from app.services.engine.base import now_ms as _now_ms

        now_ms_value = int(_now_ms())

    stats = CleanupStats(
        cutoff_ms=cutoff_ms_from(now_ms_value, hours),
        retention_hours=hours,
    )
    stats.total_before = _total_deleted

    def _finish() -> CleanupStats:
        stats.duration_ms = (time.perf_counter() - started) * 1000
        stats.total_after = _total_deleted
        return stats

    # ---- DB 不可用：安静跳过（降级，不是错误）----
    if not db_available_now():
        stats.skipped = True
        logger.debug("ticks 清理跳过：数据库当前不可用")
        return _finish()

    for _ in range(limit_batches):
        try:
            deleted = await delete_expired_batch(stats.cutoff_ms, batch)
        except Exception as exc:  # noqa: BLE001 - 兜底：清理失败不影响调度器
            logger.error("ticks 清理批次异常: %s", exc)
            stats.errors.append(f"{type(exc).__name__}: {exc}")
            break

        # None = 本批没执行成功（被熔断/超时）。**不能当成"删完了"**。
        if deleted is None:
            stats.errors.append("批次未成功执行（DB 不可用或超时）")
            logger.warning(
                "ticks 清理本批未执行（DB 不可用或超时 >%.0fs）—— 已删 %s 行，下轮继续",
                BATCH_TIMEOUT_S,
                stats.deleted,
            )
            break

        stats.batches += 1
        stats.deleted += deleted
        _total_deleted += deleted

        # 不足一批 = 已经没有过期行了，正常结束
        if deleted < batch:
            break
        # 恰好删满一批且已是最后一轮 → 说明还有剩余，记录"达上限"
        if stats.batches >= limit_batches:
            stats.hit_batch_limit = True
            break

    # ★★ 顺序很关键：**先结算再打日志**。
    #   第一版把 `logger.info(stats.describe())` 写在 `_finish()` 之前，
    #   而 `describe()` 用的是 `total_after` / `duration_ms` —— 那时它们还是默认值 0，
    #   于是日志里永远是「累计 0 行，耗时 0ms」，而 deleted 却是真实值。
    #   后果特别坏：**日志是这条链路上唯一持久的事实**（计数器重启即归零），
    #   它却说 0 —— 排查的人会以为累计从未增长。
    #   （由 tests/test_cleanup.py::test_log_records_deleted_and_cumulative 当场拦住。）
    stats = _finish()

    if stats.did_anything:
        logger.info(stats.describe())
    else:
        # 没删任何东西是**常态**（保留期内的数据本来就不该删），因此只在 debug 打。
        logger.debug(stats.describe())

    return stats

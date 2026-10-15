# 文件路径: backend/scripts/cleanup_ticks.py
# 用途: **手动执行一次** ticks 表清理（部署后立即瘦身，或本地排查时用）。
#
# 与定时任务的关系
# ------------------------------------------------------------------
#   定时任务 `app/tasks/cleanup_task.py` 每小时跑一次；本脚本只是它的**手动入口**。
#   ★ 关键：本脚本**不重新实现删除逻辑**，而是直接复用 cleanup_task 里的
#     `count_expired_ticks()` / `run_tick_cleanup()` ——
#     否则「脚本删的」与「定时任务删的」会变成两套口径，
#     改了一处忘了另一处（docs/09 S8 那类问题）就会出现「脚本说删了、任务没删」。
#
# 什么时候需要手动跑
# ------------------------------------------------------------------
#   1) 首次上线时：库里可能已经积累了几天的历史（默认保留期一算就是几十万行），
#      等到整点再清不如现在就清掉，顺便看到真实数量；
#   2) 调整了保留期（比如从 48h 改成 12h）后想立刻生效；
#   3) 磁盘告警时临时加大清理力度（`--hours 6`）。
#
# 用法
# ------------------------------------------------------------------
#   cd backend
#   ..\.venv\Scripts\python.exe -m scripts.cleanup_ticks --dry-run   # 只预览，不删
#   ..\.venv\Scripts\python.exe -m scripts.cleanup_ticks             # 按配置的保留期清
#   ..\.venv\Scripts\python.exe -m scripts.cleanup_ticks --hours 12  # 保留 12 小时
#   ..\.venv\Scripts\python.exe -m scripts.cleanup_ticks --batch-size 5000
#
#   Railway 上：
#     railway run python -m scripts.cleanup_ticks --dry-run
#
# ★ 本脚本**不需要停后端**（与 scripts/clamp_scores.py 不同）：
#   清理只删数据库里的历史行，不涉及任何**进程内存镜像** ——
#   分数/价格才有两份（Redis + 内存），ticks 只有一份。
#   后端同时也在跑清理任务也不会冲突：两边删的都是 `ts < cutoff`，幂等。

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

# 让 `python scripts/cleanup_ticks.py`（而不仅是 `python -m scripts.cleanup_ticks`）
# 也能运行 —— 与 scripts/seed_data.py / reset_channel_data.py 同一策略
BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

try:  # Windows 控制台默认 GBK，中文/特殊符号会直接崩（项目内统一做法）
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
except Exception:  # pragma: no cover
    pass

from sqlalchemy import func, select  # noqa: E402

from app.core.config import get_settings  # noqa: E402
from app.core.database import session_scope  # noqa: E402
from app.core.db_guard import run_db_task  # noqa: E402
from app.models.tick import Tick  # noqa: E402
from app.services.engine.base import now_ms  # noqa: E402
from app.tasks.cleanup_task import (  # noqa: E402
    BATCH_TIMEOUT_S,
    DEFAULT_RETENTION_HOURS,
    count_expired_ticks,
    cutoff_ms_from,
    run_tick_cleanup,
)

settings = get_settings()


async def _total_rows() -> int:
    """全表行数（清理前后对比用）。DB 不可用时返回 0。"""

    async def _job() -> int:
        async with session_scope() as session:
            result = await session.execute(select(func.count()).select_from(Tick))
            return int(result.scalar_one() or 0)

    value = await run_db_task(
        _job, label="cleanup.total_rows", timeout=BATCH_TIMEOUT_S, fallback=0
    )
    return int(value or 0)


async def main() -> int:
    parser = argparse.ArgumentParser(
        description="手动清理 ticks 表中超过保留期的行情数据（幂等，可重复执行）"
    )
    parser.add_argument(
        "--hours",
        type=int,
        default=None,
        help=f"保留最近多少小时（默认取配置 TICK_RETENTION_HOURS={DEFAULT_RETENTION_HOURS}）",
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=None,
        help=(
            "单批删除行数（默认取配置 TICK_CLEANUP_BATCH_SIZE="
            f"{settings.TICK_CLEANUP_BATCH_SIZE}）"
        ),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="只统计将删除多少行，不实际删除",
    )
    args = parser.parse_args()

    hours = int(args.hours) if args.hours else int(settings.TICK_RETENTION_HOURS)
    if hours <= 0:
        print(f"❌ --hours 必须为正整数，收到 {hours}")
        return 2

    cutoff = cutoff_ms_from(now_ms(), hours)

    print("=" * 74)
    print("ticks 表清理（行情 tick 历史）")
    print("=" * 74)
    print(f"  保留期      : {hours} 小时")
    print(f"  截止时间戳  : {cutoff}（epoch 毫秒）")
    print(f"  删除条件    : ts < {cutoff}")
    print(f"  单批行数    : {args.batch_size or settings.TICK_CLEANUP_BATCH_SIZE}")
    print("  K 线        : 不受影响（K 线在 Redis，不读本表）")
    print()

    total_before = await _total_rows()
    expired = await count_expired_ticks(cutoff)

    print(f"  清理前总行数: {total_before}")
    print(f"  其中过期行数: {expired}")
    print()

    if args.dry_run:
        print("✅ dry-run：未删除任何行。去掉 --dry-run 即执行。")
        return 0

    stats = await run_tick_cleanup(
        retention_hours=hours,
        batch_size=args.batch_size,
    )

    total_after = await _total_rows()

    print("  " + "-" * 68)
    print(f"  本次删除    : {stats.deleted} 行（{stats.batches} 批）")
    print(f"  累计（进程）: {stats.total_after} 行")
    print(f"  耗时        : {stats.duration_ms:.0f} ms")
    print(f"  清理后总行数: {total_after}")
    if stats.hit_batch_limit:
        print(
            "  ⚠️ 已达单次批数上限，本轮未删完 —— 再执行一次即可继续"
            "（或提高 TICK_CLEANUP_MAX_BATCHES）"
        )
    if stats.skipped:
        print("  ⚠️ 数据库当前不可用，本次跳过（请检查连接后重试）")
    for err in stats.errors:
        print(f"  ❌ {err}")

    # ★ 对账：删掉的行数应当等于「清理前总数 − 清理后总数」
    #   不等说明有并发写入（后端正在跑 tick）—— 那是正常的，但要**说出来**，
    #   否则下次有人看到对不上会以为是 bug。
    delta = total_before - total_after
    if delta != stats.deleted:
        print()
        print(
            f"  ℹ️ 总行数变化 {delta} 与本次删除 {stats.deleted} 不等 —— "
            "通常是后端正在写入新的 tick（并发），不是错误。"
        )

    print()
    print("✅ 完成")
    return 0 if not stats.errors else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))

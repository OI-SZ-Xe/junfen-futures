# 文件路径: backend/scripts/reset_channel_data.py
# 用途: 清空**频道相关**的旧数据（保留 channels / channel_members 表本身）。
#
# 什么时候需要它
# ------------------------------------------------------------------
#   频道资金独立改造上线时，库里已有的频道数据是**按旧语义**产生的：
#   那时频道内交易读写的是 `users.balance`（全局钱包），
#   而改造后频道内改用 `channel_accounts.balance`（独立钱包）。
#   这两套语义对不上：旧持仓的保证金/盈亏是拿全局钱包结算的，
#   留着它们会让「频道钱包」与「频道持仓」从第一天起就对不上账。
#   因此上线时把它们清掉，从干净状态开始（用户拍板 D5）。
#
#   ⚠️ 它**不删** channels 与 channel_members —— 频道本身和成员关系是有意保留的，
#      玩家再次进入同一频道仍然直接是成员（存档制 D4），只是账目从零开始。
#
# 用法
# ------------------------------------------------------------------
#   cd backend
#   python -m scripts.reset_channel_data              # 先打印将删多少行，再二次确认
#   python -m scripts.reset_channel_data --dry-run    # 只看报告，不删、也不问
#   python -m scripts.reset_channel_data --force      # 跳过二次确认（Railway Shell / 自动化）
#
#   Railway 上：
#     railway run python -m scripts.reset_channel_data --force
#
# 【删除顺序为什么不能随便换】
#   settlements → trades → orders → positions，是按**依赖方向**排的：
#   结算单引用成交、成交引用订单、订单/结算都可能被持仓的生命周期绑定。
#   若反过来先删 positions，在 PostgreSQL 上可能撞外键约束
#   （本项目的结算单用 ON DELETE SET NULL，所以大多能过，
#     但顺序本身表达的是意图 —— 不要依赖“碰巧能过”）。
#
# 【关于 channel_accounts —— 请读这段再执行】
#   需求里把它列为「如果有历史残留」时要清的对象。本脚本**包含**它，
#   但请务必明白这意味着什么：
#     · 在**上线顺序正确**时（迁移 → 本脚本 → 部署后端代码），这张表是空的，
#       删它等于没删，零风险；
#     · 若**频道已经上线且有玩家在频道里下过单**，这张表里就是玩家的真实余额 ——
#       此时执行本脚本会**把玩家的频道余额清零**。
#   因此二次确认里会把这一条单独、显眼地列出来。
#
# 【为什么「不删」的表要在最后单独报告】
#   news / channel_events / ticks 也有 channel_id，但它们**不在需求列出的删除清单里**，
#   所以本脚本**一行都不动它们**（不擅自扩大破坏范围）。
#   但只字不提也不好 —— 玩家点进频道会看到改造前的旧新闻。
#   折中做法：只在报告里打印它们的行数，由人来决定要不要另做清理。
#   （这三个表都是展示性数据，不影响账目正确性。）

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

# 让 `python scripts/reset_channel_data.py`（而不仅是 `python -m scripts.reset_channel_data`）
# 也能运行 —— 与 scripts/seed_data.py 同一策略
BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from app.core.config import get_settings  # noqa: E402
from app.core.database import AsyncSessionLocal  # noqa: E402
from app.models.channel import ChannelAccount  # noqa: E402
from app.models.order import Order  # noqa: E402
from app.models.position import Position  # noqa: E402
from app.models.settlement import Settlement  # noqa: E402
from app.models.trade import Trade  # noqa: E402

logger = logging.getLogger("reset_channel_data")

__all__ = [
    "TABLES_TO_CLEAR",
    "ClearReport",
    "count_channel_rows",
    "clear_channel_rows",
    "report_only_counts",
    "confirm",
    "run_reset",
    "main",
]


# ===========================================================================
# 表清单
# ===========================================================================
#: 要删的（按依赖方向排序）。元组 = (模型, 表名, 中文名)
TABLES_TO_CLEAR: List[Tuple[type, str, str]] = [
    (Settlement, "settlements", "结算单"),
    (Trade, "trades", "成交"),
    (Order, "orders", "订单（含未成交挂单）"),
    (Position, "positions", "持仓"),
    # channel_accounts 放最后：它是「残留余额」，逻辑上与前四张不是一类
    (ChannelAccount, "channel_accounts", "频道钱包（残留余额）"),
]

#: 只报告、**不删**的表（不在需求列出的删除清单里，不擅自扩大破坏范围）
#  它们的清单由 `_lazy_report_only_tables()` **延迟构造**（原因见该函数）——
#  这里刻意不写一个模块级常量，避免出现「有一个清单变量，但它永远是空的」这种误导。


def _lazy_report_only_tables() -> List[Tuple[type, str, str]]:
    """延迟构造「只报告」的表清单。

    ★ 为什么不在模块顶层 import 这三个模型：
      本脚本的核心职责是删账目数据（前四张表）。这三个只是附带统计，
      其中任何一个若因重构被改名/移走，都不应该让**删数据的脚本直接 import 失败**
      —— 那会让运维在最需要它的时候用不了它。
    """
    from app.models.event import ChannelEvent
    from app.models.news import News
    from app.models.tick import Tick

    return [
        (News, "news", "频道新闻"),
        (ChannelEvent, "channel_events", "频道事件"),
        (Tick, "ticks", "频道行情 tick"),
    ]


# ===========================================================================
# 结果统计
# ===========================================================================
@dataclass
class ClearReport:
    """清理结果。"""

    #: 表名 → 删除行数
    deleted: Dict[str, int] = field(default_factory=dict)
    #: 表名 → 清理前的行数（二次确认时展示）
    before: Dict[str, int] = field(default_factory=dict)
    #: 表名 → 行数（只报告、未删除）
    untouched: Dict[str, int] = field(default_factory=dict)
    #: 是否只演练（未真正删除）
    dry_run: bool = False

    @property
    def total_deleted(self) -> int:
        return sum(self.deleted.values())

    @property
    def total_before(self) -> int:
        return sum(self.before.values())


# ===========================================================================
# 计数与删除
# ===========================================================================
def count_channel_rows_stmt(model: type):  # noqa: ANN201 - SQLAlchemy Select
    """统计某张表里 `channel_id IS NOT NULL` 的行数。

    :return: 可直接 await session.execute() 的 select 语句

    ★ 用一条 SELECT count(*) 而不是把行读进内存：
      频道数据在生产上可能有几十万行（trades 尤其），
      把主键列表读进进程只为了数个数，是没有必要的风险。
    """
    return select(func.count()).select_from(model).where(model.channel_id.is_not(None))


async def count_channel_rows(session: AsyncSession, model: type) -> int:
    """执行计数。"""
    result = await session.execute(count_channel_rows_stmt(model))
    return int(result.scalar_one())


async def clear_channel_rows(session: AsyncSession, model: type) -> int:
    """删除某张表里 `channel_id IS NOT NULL` 的行。

    :return: 删除行数（rowcount；方言不支持时退化为 None → 记 0）

    ★ 用 ORM 的 `delete()` 而不是手写 SQL 字符串：
      表名、列名都来自模型，改名后这里会跟着变，不会留下拼错的静默失效。
    """
    result = await session.execute(delete(model).where(model.channel_id.is_not(None)))
    return int(result.rowcount or 0)


async def report_only_counts(session: AsyncSession) -> Dict[str, int]:
    """统计「只报告、不删」的表里的频道行数。"""
    counts: Dict[str, int] = {}
    for model, _table, _label in _lazy_report_only_tables():
        counts[_table] = await count_channel_rows(session, model)
    return counts


# ===========================================================================
# 二次确认
# ===========================================================================
def confirm(report: ClearReport, *, force: bool) -> bool:
    """把「即将发生什么」说清楚，然后要一个明确答复。

    :param force: True 时跳过提问（返回 True）
    :return: 是否继续执行

    ★★ 为什么要把它抽成**纯函数**（不碰数据库、不碰 input）：
      这样「--force 跳过提问」这条逻辑可以被独立测到，
      而不必真的去连一次库、或往 stdin 灌数据。
      （与 scripts/seed_data.py 的 reset_guard 同一考虑。）

    ★ 为什么要处理 EOFError：
      没有 --force 却被非交互方式调用（`echo | python -m ...`、某些 CI 包装）
      时，input() 会抛 EOFError。默认行为是**中止**（而不是当成同意）——
      破坏性操作在“问不到人”的时候必须停下。
    """
    if force:
        print("（--force：跳过二次确认）")
        return True

    print()
    print("=" * 68)
    print("即将删除以下数据（DELETE ... WHERE channel_id IS NOT NULL）：")
    print("=" * 68)
    for _model, table, label in TABLES_TO_CLEAR:
        count = report.before.get(table, 0)
        print(f"  · {label:<24} {table:<18} {count:>8} 行")
    print("-" * 68)
    print(f"  合计 {report.total_before} 行")
    print()
    print("⚠️  其中 `channel_accounts` 是**频道里玩家的真实余额**：")
    print("     · 若执行顺序正确（迁移 → 本脚本 → 部署后端代码），该表为空，可放心执行；")
    print("     · 若频道已上线且有玩家余额，执行会把它清零。")
    print()
    print("不会删除：channels（频道本身）、channel_members（成员关系）")
    print()

    try:
        answer = input("确认执行？输入 yes 继续，其它任意输入取消：").strip().lower()
    except EOFError:
        print("❌ 当前不是交互式终端（无法确认）→ 已取消。", file=sys.stderr)
        print("   如确认要执行，请显式加 --force。", file=sys.stderr)
        return False

    return answer == "yes"


# ===========================================================================
# 主流程
# ===========================================================================
def _is_missing_schema_error(exc: Exception) -> bool:
    """判断异常是否属于「表还没建」类错误（与 scripts/seed_data.py 同一做法）。"""
    text = f"{type(exc).__name__}: {exc}".lower()
    keywords = ("no such table", "undefinedtable", "does not exist", "relation", "undefined column")
    return any(keyword in text for keyword in keywords)


async def run_reset(session: AsyncSession, *, dry_run: bool = False) -> ClearReport:
    """执行清理。

    ⚠️ 本函数**只负责删**，不做二次确认 —— 确认由调用方（_async_main / 测试）负责。
       这样「确认」与「删」被彻底分开：任何一个测试想直接验证「删了什么」，
       都不需要绕过一个人机交互。
    """
    report = ClearReport(dry_run=dry_run)

    # ---- 1. 先计数（确认提示与最终报告都要用）----
    for model, table, _label in TABLES_TO_CLEAR:
        report.before[table] = await count_channel_rows(session, model)

    # ---- 2. 删除（按依赖顺序）----
    for model, table, _label in TABLES_TO_CLEAR:
        if dry_run:
            report.deleted[table] = 0
            continue
        report.deleted[table] = await clear_channel_rows(session, model)

    # ---- 3. 只报告、不删的表 ----
    # ⚠️ dry-run 与正式执行都要统计（它对两种模式都是纯读操作）
    report.untouched = await report_only_counts(session)

    if dry_run:
        # ★ dry-run 必须回滚：本函数里所有语句都是读 + 删，
        #   而“读”不需要回滚 —— 但为了将来有人在这里加写操作时不出事，
        #   统一由最后 rollback 保证「dry-run 绝不留痕迹」。
        await session.rollback()
    else:
        await session.commit()

    return report


def _print_report(report: ClearReport) -> None:
    """打印清理结果。"""
    print()
    print("=" * 68)
    print("频道数据清理" + ("（dry-run：未真正删除）" if report.dry_run else "完成"))
    print("=" * 68)
    for _model, table, label in TABLES_TO_CLEAR:
        before = report.before.get(table, 0)
        if report.dry_run:
            print(f"  {label:<24} {table:<18} 将删除 {before:>8} 行")
        else:
            deleted = report.deleted.get(table, 0)
            note = "" if deleted == before else f"（清理前 {before} 行）"
            print(f"  {label:<24} {table:<18} 已删除 {deleted:>8} 行 {note}")
    print("-" * 68)
    if report.dry_run:
        print(f"合计将删除 {report.total_before} 行")
    else:
        print(f"合计已删除 {report.total_deleted} 行")

    if report.untouched:
        print()
        print("以下表**未删除**（不在清理清单里，仅提示行数）：")
        for _model, table, label in _lazy_report_only_tables():
            count = report.untouched.get(table, 0)
            print(f"  · {label:<24} {table:<18} {count:>8} 行（保留）")
        if any(report.untouched.values()):
            print("  如需一并清理，请与维护者确认后单独处理 —— 它们不影响账目正确性。")
    print("=" * 68)


async def _async_main(args: argparse.Namespace) -> int:
    """异步主流程。"""
    settings = get_settings()
    logger.info(
        "开始清理频道数据（数据库=%s，dry_run=%s，force=%s）",
        settings.database_url_masked,
        args.dry_run,
        args.force,
    )

    try:
        async with AsyncSessionLocal() as session:
            # ---- 第一步：只读一遍，拿到各表行数 ----
            before = ClearReport()
            for model, table, _label in TABLES_TO_CLEAR:
                before.before[table] = await count_channel_rows(session, model)

            if before.total_before == 0:
                # 没有数据要删：直接成功退出（幂等 —— 重跑本脚本是安全的）
                print()
                print("✅ 没有需要清理的频道数据（所有清单表均为 0 行）—— 无需操作。")
                untouched = await report_only_counts(session)
                if any(untouched.values()):
                    print()
                    print("注意：以下表里有频道数据，但本脚本不删它们：")
                    for _model, table, label in _lazy_report_only_tables():
                        print(f"  · {label:<24} {table:<18} {untouched.get(table, 0):>8} 行（保留）")
                return 0

            # ---- 第二步：二次确认（--dry-run 不问）----
            if not args.dry_run and not confirm(before, force=args.force):
                print("已取消，未做任何改动。")
                return 0

            # ---- 第三步：真正清理 ----
            report = await run_reset(session, dry_run=args.dry_run)
    except Exception as exc:  # noqa: BLE001 - 统一给出可操作的提示
        if _is_missing_schema_error(exc):
            print(
                "❌ 数据库表不存在：请先执行数据库迁移，再清理频道数据。\n"
                "   alembic upgrade head\n"
                "   python -m scripts.reset_channel_data --force\n"
                "（Railway 上：railway run alembic upgrade head）",
                file=sys.stderr,
            )
            return 3
        raise

    _print_report(report)
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    """命令行入口。"""
    parser = argparse.ArgumentParser(
        prog="python -m scripts.reset_channel_data",
        description="清空频道相关的旧数据（保留 channels / channel_members 表本身）",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="跳过二次确认（Railway Shell / 自动化执行时需要）",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="只统计并打印将要删除的行数，不写数据库，也不提问",
    )
    parser.add_argument(
        "--quiet",
        action="store_true",
        help="减少日志输出（只保留最终汇总）",
    )
    args = parser.parse_args(argv)

    if not logging.getLogger().handlers:
        logging.basicConfig(
            level=logging.WARNING if args.quiet else logging.INFO,
            format="%(levelname)-5.5s [%(name)s] %(message)s",
        )

    return asyncio.run(_async_main(args))


if __name__ == "__main__":
    raise SystemExit(main())

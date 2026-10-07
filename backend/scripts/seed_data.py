# 文件路径: backend/scripts/seed_data.py
# 用途: 灌入种子数据 —— 成就定义（42 条）与超级导演账号。**幂等**，可重复执行。
#
# 用法
# ------------------------------------------------------------------
#   cd backend
#   python -m scripts.seed_data              # 幂等灌入（已存在则更新）
#   python -m scripts.seed_data --reset      # 先清空种子数据再灌（开发重置）
#   python -m scripts.seed_data --dry-run    # 只打印将要做的改动，不写库
#   python -m scripts.seed_data --reset --force   # 生产环境也允许重置（危险）
#
#   Railway 上：
#     railway run python -m scripts.seed_data
#
# 幂等怎么做到的
# ------------------------------------------------------------------
#   全部走 `INSERT ... ON CONFLICT (...) DO UPDATE`（PostgreSQL 与 SQLite 都支持）：
#     · achievements 按 `code` 冲突（有唯一索引）→ 已存在则更新名称/描述/trigger/hidden；
#     · users 按 `username` 冲突（有唯一索引）→ 已存在则更新密码哈希与角色。
#   因此重复执行不会报错、不会产生重复行。
#
#   ★ 两个必须知道的实现细节（都是实测踩出来的）：
#
#   1) **必须按方言选择 insert 实现**。
#      `sqlalchemy.dialects.sqlite.insert()` 用 PostgreSQL 方言编译会直接抛
#      `AttributeError: 'OnConflictDoUpdate' object has no attribute 'constraint_target'`。
#      所以这里用 `_insert_for(session)` 按当前方言返回正确的 insert。
#
#   2) **upsert 之后不要在同一会话里读回来判断结果**。
#      `expire_on_commit=False`（本项目生产配置）下，upsert 走的是「数据库端更新」，
#      ORM 身份映射里缓存的仍是旧对象属性，读回来会是**旧值**（实测踩到：
#      明明更新成功，却读到旧密码，看起来像 upsert 失效）。
#      因此本脚本的统计用「执行前先查一遍 code 集合」的方式，不依赖回读。
#
# 为什么不需要灌品种数据
# ------------------------------------------------------------------
#   8 科 + 3 班级的价格与 sigma 是价格引擎的**内存常量**
#   （app/services/engine/symbols.py）。它们每 500ms 被引擎读写，落库毫无收益，
#   因此**没有 symbols 表**，本脚本也就无需灌品种（已与需求方确认）。

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

# 让 `python scripts/seed_data.py`（而不仅是 `python -m scripts.seed_data`）也能运行
BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from app.constants import (  # noqa: E402
    ACHIEVEMENTS,
    HIDDEN_ACHIEVEMENT_COUNT,
    SEED_VERSION,
    validate_definitions,
)
from app.core.config import get_settings  # noqa: E402
from app.core.database import AsyncSessionLocal  # noqa: E402
from app.core.security import hash_password, verify_password  # noqa: E402
from app.models.achievement import Achievement, UserAchievement  # noqa: E402
from app.models.base import UserRole  # noqa: E402
from app.models.user import User  # noqa: E402

logger = logging.getLogger("seed_data")

__all__ = [
    "SeedReport",
    "insert_for_dialect",
    "seed_achievements",
    "seed_super_director",
    "reset_seed_data",
    "run_seed",
    "reset_guard",
    "main",
]


# ===========================================================================
# 结果统计
# ===========================================================================
@dataclass
class SeedReport:
    """一次种子执行的结果（用于打印汇总，也便于测试断言）。"""

    inserted: int = 0            # 新插入的成就数
    updated: int = 0             # 被更新（定义有变化）的成就数
    unchanged: int = 0           # 已是最新、无需改动的成就数
    director_action: str = ""    # created / updated / unchanged / skipped
    director_username: str = ""
    reset_performed: bool = False
    reset_deleted: Dict[str, int] = field(default_factory=dict)
    dry_run: bool = False

    @property
    def achievements_total(self) -> int:
        return self.inserted + self.updated + self.unchanged

    def as_dict(self) -> Dict[str, Any]:
        return {
            "seed_version": SEED_VERSION,
            "inserted": self.inserted,
            "updated": self.updated,
            "unchanged": self.unchanged,
            "achievements_total": self.achievements_total,
            "director_action": self.director_action,
            "director_username": self.director_username,
            "reset_performed": self.reset_performed,
            "reset_deleted": dict(self.reset_deleted),
            "dry_run": self.dry_run,
        }


# ===========================================================================
# 方言适配
# ===========================================================================
def insert_for_dialect(session: AsyncSession):
    """按当前数据库方言返回正确的 insert 构造器。

    :param session: 异步会话
    :return: `sqlalchemy.dialects.sqlite.insert` 或 `postgresql.insert`

    ⚠️ 不能混用：`sqlite.insert()` 生成的语句用 PG 方言编译会报
    `'OnConflictDoUpdate' object has no attribute 'constraint_target'`（实测）。
    """
    dialect_name = session.bind.dialect.name  # 异步会话的 bind 是 AsyncEngine
    if dialect_name == "sqlite":
        return sqlite_insert
    if dialect_name == "postgresql":
        return pg_insert
    raise RuntimeError(
        f"不支持的数据库方言 {dialect_name!r}：ON CONFLICT 需要 sqlite 或 postgresql"
    )


def _spec_values(spec) -> Dict[str, Any]:  # noqa: ANN001 - AchievementSpec
    """把成就定义转成入库用的列值。"""
    return {
        "code": spec.code,
        "name": spec.name,
        "description": spec.description,
        "trigger": spec.trigger,
        "hidden": spec.hidden,
    }


# ===========================================================================
# 成就
# ===========================================================================
async def seed_achievements(session: AsyncSession, *, dry_run: bool = False) -> Tuple[int, int, int]:
    """幂等灌入全部成就定义。

    :return: (新增数, 更新数, 未变数)

    做法：
      1) 先查出库中已有的 code → 定义（含当前值）
      2) 对每条定义判断：不存在 → 新增；存在但字段不同 → 更新；完全相同 → 跳过
      3) 新增/更新统一走 ON CONFLICT（即使判断有竞态也不会报错）
    """
    validate_definitions()  # 定义本身有错就立刻炸掉，不要灌脏数据

    insert_fn = insert_for_dialect(session)

    # ---- 执行前快照（用于统计，且规避身份映射缓存问题）----
    existing_rows = (await session.execute(select(Achievement))).scalars().all()
    existing: Dict[str, Achievement] = {row.code: row for row in existing_rows}

    to_insert: List[Any] = []
    to_update: List[Any] = []
    unchanged = 0

    for spec in ACHIEVEMENTS:
        values = _spec_values(spec)
        current = existing.get(spec.code)

        if current is None:
            to_insert.append(spec)
            continue

        # 逐字段比较，只有真正不同才算「更新」
        changed = (
            current.name != spec.name
            or current.description != spec.description
            or (current.trigger or {}) != spec.trigger
            or bool(current.hidden) != bool(spec.hidden)
        )
        if changed:
            to_update.append(spec)
        else:
            unchanged += 1

    if dry_run:
        logger.info(
            "[dry-run] 成就：新增 %d、更新 %d、未变 %d",
            len(to_insert),
            len(to_update),
            unchanged,
        )
        return len(to_insert), len(to_update), unchanged

    # ---- 逐条 upsert ----
    # 逐条而不是批量 values(list)：批量 upsert 无法对每行应用不同的 set_，
    # 而成就定义本来就只有 42 条，逐条完全够用且语义清晰。
    for spec in to_insert + to_update:
        values = _spec_values(spec)
        stmt = insert_fn(Achievement).values(**values)
        stmt = stmt.on_conflict_do_update(
            index_elements=[Achievement.code],
            # 冲突时更新「可变的展示字段」；code 是冲突键本身，无需更新
            set_={
                "name": stmt.excluded.name,
                "description": stmt.excluded.description,
                "trigger": stmt.excluded.trigger,
                "hidden": stmt.excluded.hidden,
            },
        )
        await session.execute(stmt)

    await session.flush()
    logger.info(
        "成就已灌入：新增 %d、更新 %d、未变 %d（共 %d 条定义）",
        len(to_insert),
        len(to_update),
        unchanged,
        len(ACHIEVEMENTS),
    )
    return len(to_insert), len(to_update), unchanged


# ===========================================================================
# 超级导演
# ===========================================================================
async def seed_super_director(
    session: AsyncSession,
    *,
    username: Optional[str] = None,
    password: Optional[str] = None,
    dry_run: bool = False,
) -> Tuple[str, str]:
    """幂等创建/更新超级导演账号。

    :return: (执行动作, 用户名)。动作取值：created / updated / unchanged / skipped

    **为什么不给空密码也建账号**：
      创建 `super_director` 是高权限操作。若 SUPER_DIRECTOR_PASSWORD 未配置，
      宁可**跳过并告警**，也绝不能建出一个空密码的超管账号 ——
      那等于把整个系统敞开。生产环境启动时 config 已强制要求该变量非空。

    :return: (执行动作, 用户名)。动作取值：created / updated / unchanged / skipped

    **为什么用 None 作「未提供」的哨兵值（而不是空串）**：
      这样能区分两种语义：
        · `username=None`      → 未提供，从 settings 读（CLI 走的路径）
        · `username=""`       → 显式传空 → 跳过（测试/禁用场景）
      若写成 `(username or settings.X)`，空串会能回退到 settings，
      导致「显式要求跳过」变成「偷偷创建了一个账号」（实测踩到）。
      密码参数已经是这个语义，此处保持一致。
    """
    settings = get_settings()
    name = (settings.SUPER_DIRECTOR_USERNAME if username is None else username) or ""
    name = name.strip()
    raw_password = password if password is not None else settings.SUPER_DIRECTOR_PASSWORD

    if not name:
        logger.warning("未配置 SUPER_DIRECTOR_USERNAME，跳过超级导演账号")
        return "skipped", ""
    if not raw_password:
        logger.warning(
            "未配置 SUPER_DIRECTOR_PASSWORD，**跳过**超级导演账号创建。"
            "（出于安全考虑不会创建空密码账号；请在 .env 或环境变量里设置后重跑）"
        )
        return "skipped", name

    insert_fn = insert_for_dialect(session)

    # 先查（同样的原因：upsert 后回读会被身份映射缓存影响）
    existing_user = (
        await session.execute(select(User).where(User.username == name))
    ).scalars().first()

    # ---- 已存在：判断是否真的需要更新 ----
    if existing_user is not None:
        role_value = (
            existing_user.role.value
            if isinstance(existing_user.role, UserRole)
            else str(existing_user.role)
        )
        password_ok = verify_password(raw_password, existing_user.password_hash or "")
        role_ok = role_value == UserRole.SUPER_DIRECTOR.value

        if password_ok and role_ok:
            logger.info("超级导演 %s 已是最新，无需改动", name)
            return "unchanged", name

        if dry_run:
            logger.info("[dry-run] 超级导演 %s 需要更新（密码或角色变化）", name)
            return "updated", name

        existing_user.password_hash = hash_password(raw_password)
        existing_user.role = UserRole.SUPER_DIRECTOR
        existing_user.frozen = False  # 系统账号不应被断线冻结逻辑锁住
        await session.flush()
        logger.info("超级导演 %s 已更新（密码或角色变化）", name)
        return "updated", name

    # ---- 不存在：创建 ----
    if dry_run:
        logger.info("[dry-run] 超级导演 %s 将被创建", name)
        return "created", name

    values = {
        "username": name,
        "password_hash": hash_password(raw_password),
        "role": UserRole.SUPER_DIRECTOR.value,
        "frozen": False,
    }
    stmt = insert_fn(User).values(**values)
    stmt = stmt.on_conflict_do_update(
        index_elements=[User.username],
        # 竞态保护：若刚好有人同时创建了同名账号，退化为「更新密码」而不是报错
        set_={
            "password_hash": stmt.excluded.password_hash,
            "role": stmt.excluded.role,
            "frozen": stmt.excluded.frozen,
        },
    )
    await session.execute(stmt)
    await session.flush()
    logger.info("超级导演 %s 已创建", name)
    return "created", name


# ===========================================================================
# 重置
# ===========================================================================
async def reset_seed_data(session: AsyncSession, *, dry_run: bool = False) -> Dict[str, int]:
    """清空种子数据（供 --reset 使用）。

    :return: {表名: 删除行数}

    **删除顺序很重要**：
      user_achievements 先删 —— 它引用 achievements.id；
      若先删 achievements，要么外键报错，要么玩家解锁记录变成悬空引用。
    另外会删除超级导演账号本身（用户名匹配才删，不动其它用户）。
    """
    settings = get_settings()
    deleted: Dict[str, int] = {}

    # ---- 1. 玩家成就解锁记录 ----
    unlock_count = (
        await session.execute(select(func.count()).select_from(UserAchievement))
    ).scalar_one()
    if not dry_run and unlock_count:
        await session.execute(delete(UserAchievement))
    deleted["user_achievements"] = int(unlock_count)

    # ---- 2. 成就定义 ----
    achievement_count = (
        await session.execute(select(func.count()).select_from(Achievement))
    ).scalar_one()
    if not dry_run and achievement_count:
        await session.execute(delete(Achievement))
    deleted["achievements"] = int(achievement_count)

    # ---- 3. 超级导演账号（只删用户名匹配的那一个）----
    name = (settings.SUPER_DIRECTOR_USERNAME or "").strip()
    director_count = 0
    if name:
        director_count = int(
            (
                await session.execute(
                    select(func.count()).select_from(User).where(User.username == name)
                )
            ).scalar_one()
        )
        if not dry_run and director_count:
            # 注意：users 的外键多为 ON DELETE CASCADE，
            # 删除超管会连带删除其名下的频道成员关系等从属数据（开发重置场景可接受）
            await session.execute(delete(User).where(User.username == name))
    deleted["super_director"] = director_count

    if not dry_run:
        await session.flush()
    logger.info("已清理种子数据：%s", deleted)
    return deleted


# ===========================================================================
# 编排
# ===========================================================================
async def run_seed(
    session: AsyncSession,
    *,
    reset: bool = False,
    dry_run: bool = False,
) -> SeedReport:
    """执行一次完整的种子流程。

    :param session: 异步会话（调用方负责事务边界）
    :param reset:   是否先清空种子数据
    :param dry_run: 只统计不写库
    """
    report = SeedReport(dry_run=dry_run)

    if reset:
        report.reset_performed = True
        report.reset_deleted = await reset_seed_data(session, dry_run=dry_run)

    inserted, updated, unchanged = await seed_achievements(session, dry_run=dry_run)
    report.inserted = inserted
    report.updated = updated
    report.unchanged = unchanged

    action, username = await seed_super_director(session, dry_run=dry_run)
    report.director_action = action
    report.director_username = username

    return report


# ===========================================================================
# CLI
# ===========================================================================
def _print_report(report: SeedReport) -> None:
    """打印人类可读的汇总。"""
    mode = "（dry-run，未写库）" if report.dry_run else ""
    print()
    print("=" * 68)
    print(f"种子数据执行结果{mode}  版本 {SEED_VERSION}")
    print("=" * 68)

    if report.reset_performed:
        print("重置（已清理）：")
        for table, count in report.reset_deleted.items():
            print(f"  · {table:20} 删除 {count} 行")
        print()

    print(f"成就定义（共 {len(ACHIEVEMENTS)} 条，其中隐藏 {HIDDEN_ACHIEVEMENT_COUNT} 条）：")
    print(f"  · 新增 {report.inserted}")
    print(f"  · 更新 {report.updated}")
    print(f"  · 未变 {report.unchanged}")

    action_labels = {
        "created": "已创建",
        "updated": "已更新",
        "unchanged": "无需改动",
        "skipped": "已跳过（未配置密码）",
    }
    print()
    print(f"超级导演账号 {report.director_username or '（未配置用户名）'}：")
    print(f"  · {action_labels.get(report.director_action, report.director_action)}")
    print("=" * 68)


def _is_missing_schema_error(exc: Exception) -> bool:
    """判断异常是否属于「表还没建」类错误。

    PostgreSQL: `UndefinedTable`（relation "achievements" does not exist）
    SQLite:     `no such table: achievements`
    两种都容易被误当成「种子脚本坏了」，实际上只是**忘了先跑迁移**。
    （部署流程就是 `alembic upgrade head` → `seed_data`，很容易先后者。）
    """
    text = f"{type(exc).__name__}: {exc}".lower()
    keywords = (
        "no such table",
        "undefinedtable",
        "does not exist",
        "relation",
        "undefined column",
    )
    return any(keyword in text for keyword in keywords)


def reset_guard(args: argparse.Namespace, settings) -> Optional[int]:  # noqa: ANN001
    """生产环境防误操作守卫。

    :return: 非 None 表示应直接以此退出码结束；None 表示放行

    ★ 抽成独立纯函数而不是写在 _async_main 里：
      它不碰数据库、不碰网络，因此可以被单测直接调用；
      否则要测「--force 后放行」就必须真去连一次库（实测会卡 2 秒超时）。
    """
    if args.reset and settings.is_production and not args.force:
        print(
            "❌ 当前是生产环境（APP_ENV=production），--reset 会删除成就定义与解锁记录。\n"
            "   如确实需要，请显式加 --force。",
            file=sys.stderr,
        )
        return 2
    return None


async def _async_main(args: argparse.Namespace) -> int:
    """异步主流程。"""
    settings = get_settings()

    # ---- 生产环境防误操作 ----
    blocked = reset_guard(args, settings)
    if blocked is not None:
        return blocked

    logger.info(
        "开始灌入种子数据（数据库=%s，reset=%s，dry_run=%s）",
        settings.database_url_masked,
        args.reset,
        args.dry_run,
    )

    try:
        async with AsyncSessionLocal() as session:
            try:
                report = await run_seed(session, reset=args.reset, dry_run=args.dry_run)
                if args.dry_run:
                    await session.rollback()  # dry-run 不留任何改动
                else:
                    await session.commit()
            except Exception:
                await session.rollback()
                raise
    except Exception as exc:  # noqa: BLE001 - 统一给出可操作的提示
        if _is_missing_schema_error(exc):
            print(
                "❌ 数据库表不存在：请先执行数据库迁移，再灌入种子数据。\n"
                "   alembic upgrade head\n"
                "   python -m scripts.seed_data\n"
                "（Railway 上：railway run alembic upgrade head）",
                file=sys.stderr,
            )
            return 3
        raise

    _print_report(report)

    if report.director_action == "skipped":
        print()
        print("⚠️  超级导演账号未创建：请在环境变量里设置 SUPER_DIRECTOR_PASSWORD 后重跑。")
        return 1
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    """命令行入口。"""
    parser = argparse.ArgumentParser(
        prog="python -m scripts.seed_data",
        description="灌入种子数据（成就定义 + 超级导演账号）；幂等，可重复执行",
    )
    parser.add_argument(
        "--reset",
        action="store_true",
        help="先清空种子数据（成就定义、玩家解锁记录、超级导演账号）再灌入；用于开发环境重置",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="只打印将要做的改动，不写数据库",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="允许在生产环境执行 --reset（默认拒绝，防误操作）",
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

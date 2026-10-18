"""add strategy started_at

Revision ID: b7f3a91c4e02
Revises: 22c175edf0f0
Create Date: 2026-10-18 07:15:00.000000+00:00

⚠️ 本文件是**手写**的，不是 `alembic revision --autogenerate` 生成的。
   原因：执行本任务的环境里没有安装 SQLAlchemy（`import sqlalchemy` → ModuleNotFoundError），
   而 `scripts/gen_migration.py` 与 `alembic` 都依赖它。
   ⇒ 合并前请在有依赖的环境里跑一次下面这条命令，**用生成结果替换本文件**：

       python -m scripts.gen_migration "add strategy started_at"

   预期差异只有 revision id 与 Create Date；列定义应与本文件一致
   （`strategies.started_at`，DateTime，nullable）。

关于这一列
------------------------------------------------------------------
「全自动睡后收入」（连续运行 > 24h）与「全栈韭菜」（每个引擎运行 > 1 分钟）
需要**真正的运行时长**，而现有三列都算不出来：

  · `created_at`  —— 创建时刻，策略可能创建后放几天才启动；
  · `last_run_at` —— 每轮 AI 分析都刷新，只有值、没有起点；
  · `updated_at`  —— 带 `onupdate=func.now()`，**任何**写都刷新
    （池子变动 / 累计盈亏 / last_run_at 都会），于是 `now - updated_at` 恒 ≈ 0。

写入时机（由 services 层保证，不在本迁移范围内）：
  · idle / paused / insufficient_funds → running 时**写**（start 与 resume 都写）；
  · pause / stop / 爆仓 / 离线自动暂停**都不清除**它。
  ⇒ `status='running'` 时 `now - started_at` 就是本次连续运行时长（不含暂停）。

关于回填
------------------------------------------------------------------
存量数据里可能已有 `status='running'` 的策略（线上已经在跑）。
它们的 `started_at` 为 NULL 会怎样：
  · 成就判定把 NULL 当作「不知道何时开始」→ 不解锁（安全侧，不会误发成就）；
  · 但玩家会真的少拿成就，而且**永远不会补发**（成就是一次性的）。
因此这里做一次回填，取"最接近真相"的近似值：
    started_at = COALESCE(last_run_at, created_at)
  · `last_run_at` 是最近一次 AI 分析时刻，比 created_at 更接近"这一轮从何时开始"；
  · 都为 NULL 时退回 created_at（建表时 NOT NULL，所以一定有值）。
  代价：如果某策略 20 小时前启动、最近一次分析是 1 分钟前，
  回填后它只需要再跑 4 小时就满足 24h —— 即**可能提前**解锁。
  这是刻意选择：成就的叙事是"你挂机挂了很久"，早一点发比永远发不出来好；
  而且回填只影响迁移这一刻正在跑的存量策略，之后新建的都走精确路径。

★ 回填只动 `started_at IS NULL` 的行 → **可安全重放**
  （重复执行不会覆盖 service 层写入的真实起点）。

本地验证（不需要 PostgreSQL）
------------------------------------------------------------------
    ALEMBIC_DATABASE_URL=sqlite+aiosqlite:///./dev.db alembic upgrade head
    ALEMBIC_DATABASE_URL=sqlite+aiosqlite:///./dev.db alembic downgrade -1

★ 兼容 `alembic upgrade --sql`（离线生成 SQL）：离线时无法反射数据库，
  存在性判断退化为「按列不存在生成 ADD COLUMN」，由人工审阅生成的 SQL。

生产执行（Railway）
------------------------------------------------------------------
    railway run alembic upgrade head
"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "b7f3a91c4e02"
down_revision: Union[str, None] = "22c175edf0f0"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _column_exists(table_name: str, column_name: str) -> "bool | None":
    """目标库里是否已经有这一列。**返回 None 表示“当前模式下无法判断”**。

    ★ 三种情况都要处理（与 a145 那条迁移同一套做法，理由也一样）：
      1) 正常升级：反射数据库，如实返回 True / False；
      2) 列已存在（现场手工补过列，或本迁移在上一个环境跑过而 version 表没动）
         → 必须跳过 ADD COLUMN，否则抛 DuplicateColumn，部署失败；
      3) `alembic upgrade --sql`（离线只生成 SQL，不连库）→ `op.get_bind()` 给的是
         MockConnection，**不支持反射**，`sa.inspect()` 会抛
         `NoInspectionAvailable`。此时返回 None = 按“列不存在”生成规范 SQL，
         交给人工审阅（这正是 `--sql` 模式存在的意义）。
    """
    if op.get_context().as_sql:
        return None
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    return any(col["name"] == column_name for col in inspector.get_columns(table_name))


def upgrade() -> None:
    """升级：给 strategies 加 started_at 并回填存量 running 行（可安全重放）。"""
    # ---- 1. 加列（可空：NULL = 不知道何时开始，判定按“不解锁”处理）----
    exists = _column_exists("strategies", "started_at")
    if exists is None:
        print(
            "[b7f3a91c4e02] 离线模式（--sql）：无法反射数据库，按“列不存在”生成 ADD COLUMN。"
            "若目标库已有该列，请手工删除生成的 ADD COLUMN 后再执行。"
        )
    elif exists:
        print("[b7f3a91c4e02] strategies.started_at 已存在，跳过 ADD COLUMN（仍会回填补齐 NULL 行）")

    if exists is not True:
        with op.batch_alter_table("strategies", schema=None) as batch_op:
            batch_op.add_column(
                sa.Column(
                    "started_at",
                    sa.DateTime(),
                    nullable=True,
                    comment="本次开始运行的时刻（进入 running 时写；用于连续运行时长类成就）",
                )
            )

    # ---- 2. 回填：只动「正在运行且 started_at 为 NULL」的行 ----
    #
    # ★ 为什么限定 status = 'running'：只有 running 的策略才有“本次运行起点”这个概念；
    #   paused / stopped 的回填没有意义（恢复时会由 service 层重写）。
    # ★ 为什么用 COALESCE(last_run_at, created_at)：
    #   last_run_at 更接近“这一轮什么时候开始跑的”；它为 NULL（还没跑过一轮）时
    #   退回 created_at（建表时 NOT NULL，一定有值）。
    # ★ 为什么只改 NULL 行：可安全重放 —— 重复执行不会覆盖 service 层写入的真实起点。
    op.execute(
        sa.text(
            "UPDATE strategies SET started_at = COALESCE(last_run_at, created_at) "
            "WHERE started_at IS NULL AND status = 'running'"
        )
    )


def downgrade() -> None:
    """回滚：去掉列（列不存在时静默跳过）。

    ⚠️ 回滚会丢失所有运行起点 → 「全自动睡后收入」「全栈韭菜」不再可达成
    （判定遇到 NULL 一律不解锁，不会误发）。这是可接受的降级行为。
    """
    exists = _column_exists("strategies", "started_at")
    if exists is False:
        print("[b7f3a91c4e02] strategies.started_at 不存在，跳过 DROP COLUMN")
        return
    with op.batch_alter_table("strategies", schema=None) as batch_op:
        batch_op.drop_column("started_at")

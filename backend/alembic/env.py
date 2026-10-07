# 文件路径: backend/alembic/env.py
# 用途: Alembic 运行环境 —— 注册模型元数据、解析数据库地址、执行迁移。
#
# 三种运行方式（本文件同时支持）
# ------------------------------------------------------------------
#   1) 线上 / 部署（PostgreSQL，异步驱动 asyncpg）
#        DATABASE_URL=postgresql+asyncpg://...
#        alembic upgrade head
#
#   2) 本地开发（SQLite，异步驱动 aiosqlite，**不需要装 PG**）
#        ALEMBIC_DATABASE_URL=sqlite+aiosqlite:///./dev.db
#        alembic upgrade head
#        alembic revision --autogenerate -m "xxx"   # 本地也能生成迁移
#
#   3) 离线模式（只打印 SQL，不连库）
#        alembic upgrade head --sql > schema.sql
#
# 【数据库地址的解析优先级】
#   ① 环境变量 ALEMBIC_DATABASE_URL（专用于迁移，可与业务库不同）
#   ② alembic.ini 里的 sqlalchemy.url（默认留空，不写死密码）
#   ③ app.core.config.settings.DATABASE_URL（与业务代码同一个真源）
#   这样「部署时」不用配任何东西就能工作，而「本地想用 SQLite」只需设一个变量。
#
# 【为什么 SQLite 模式要单独处理】
#   模型是为 PostgreSQL 写的（BigInteger 主键 + JSONB），SQLite 不认这两个类型。
#   因此在 SQLite 模式下：
#     · 调用 app.core.sqlite_compat 注册类型降级钩子（BigInteger→INTEGER、JSONB→JSON）
#     · 开启 render_as_batch=True —— SQLite 不支持 ALTER COLUMN，
#       batch 模式会用「建新表 + 迁数据 + 改名」来模拟，否则日后改字段直接报错
#   PostgreSQL 模式则完全走原生路径，不受任何影响。

from __future__ import annotations

import asyncio
import logging
import sys
from logging.config import fileConfig
from pathlib import Path

from alembic import context
from sqlalchemy import pool
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import async_engine_from_config

# ---------------------------------------------------------------------------
# 让 `import app.*` 可用
# ---------------------------------------------------------------------------
# alembic.ini 里已配 prepend_sys_path = .，但直接 `python -m alembic` 从别的目录
# 运行时不一定生效，这里再兜一层（与 tests/conftest.py 同一策略）。
BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from app.core.alembic_support import masked_url, resolve_database_url  # noqa: E402
from app.core.database import Base  # noqa: E402
from app.core.sqlite_compat import is_sqlite_url, register_sqlite_type_hooks  # noqa: E402

# ★ 必须导入模型包，让所有表注册到 Base.metadata
#   否则 autogenerate 会认为「数据库该清空」（一个表都发现不到，会生成 drop 全部表的迁移）。
import app.models  # noqa: E402

# 本导入的**唯一作用就是副作用**（注册表）。显式引用一次，
# 避免静态检查（pyflakes/ruff）把它当成无用导入而不小心删掉 ——
# 删掉的后果是 autogenerate 生成「删除全部 16 张表」的迁移，非常危险。
_ = app.models

# ---------------------------------------------------------------------------
# Alembic 配置对象
# ---------------------------------------------------------------------------
config = context.config

# 让 alembic.ini 里的 [loggers] / [handlers] / [formatters] 生效。
# 若 ini 里没配（或独立调用 env.py），退化为一条基本配置，避免无日志可看。
if config.config_file_name is not None:
    fileConfig(config.config_file_name, disable_existing_loggers=False)
else:  # pragma: no cover - 仅在非标准调用方式下触发
    logging.basicConfig(level=logging.INFO, format="%(levelname)-5.5s [%(name)s] %(message)s")

logger = logging.getLogger("alembic.env")

# ★ autogenerate 的比较基准：与业务代码共用同一个 Base.metadata
target_metadata = Base.metadata


# ===========================================================================
# 数据库地址解析
# ===========================================================================
# 具体解析逻辑（含优先级与密码脱敏）在 app/core/alembic_support.py 里，
# 原因：env.py 无法被当作普通模块导入（模块顶层就要用 alembic.context），
# 放在那边才能单测。这里只负责把 ini 里的值传给它。
def _resolve_url() -> str:
    """按优先级解析迁移要用的数据库地址（详见 alembic_support 模块 docstring）。"""
    return resolve_database_url(config.get_main_option("sqlalchemy.url"))


# ===========================================================================
# 迁移执行（同步回调，由 async 侧通过 run_sync 调用）
# ===========================================================================
def do_run_migrations(connection: Connection) -> None:
    """真正执行迁移：把连接交给 Alembic 上下文。"""
    url = str(connection.engine.url)
    use_batch = is_sqlite_url(url)

    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        # ---- 让 autogenerate 更严格（默认这两项是关的）----
        # compare_type：列类型变化也生成迁移（如 String(16) → String(32)）
        compare_type=True,
        # compare_server_default：服务端默认值变化也生成迁移（如 DEFAULT 改动）
        compare_server_default=True,
        # ---- SQLite 专用 ----
        # batch 模式用「建新表 + 迁数据 + 改名」模拟 SQLite 不支持的 ALTER
        render_as_batch=use_batch,
        # 保证迁移上下文里的命名规范与 Base.metadata 一致，
        # 否则新加约束可能生成与模型不同的名字，导致后续 autogenerate 反复报差异
        include_schemas=False,
        # 给迁移脚本注入可读的版本信息
        version_table="alembic_version",
    )

    with context.begin_transaction():
        context.run_migrations()


# ===========================================================================
# 离线模式（--sql）：只生成 SQL，不连数据库
# ===========================================================================
def run_migrations_offline() -> None:
    """离线模式：把 SQL 打印到标准输出（用于人工审核或交给 DBA 执行）。"""
    url = _resolve_url()
    use_batch = is_sqlite_url(url)

    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
        compare_server_default=True,
        render_as_batch=use_batch,
    )

    logger.info("离线模式：生成 SQL（数据库=%s）", masked_url(url))
    with context.begin_transaction():
        context.run_migrations()


# ===========================================================================
# 在线模式（异步引擎）
# ===========================================================================
def _build_engine_config(url: str) -> dict:
    """构造 async_engine_from_config 需要的配置字典。"""
    return {
        "sqlalchemy.url": url,
        # 迁移是低频操作，用 NullPool 避免长连接被中间件掐断
        "sqlalchemy.poolclass": pool.NullPool,
    }


async def run_async_migrations(url: str) -> None:
    """用异步引擎执行迁移。

    ⚠️ 两个易错点：
      1) 必须用 async_engine_from_config（而不是 create_async_engine），
         否则拿到的连接不是 AsyncConnection，context.configure 会报类型不符。
      2) 用 NullPool：迁移是一次性操作，连接池只会带来「连接被复用但状态过期」
         这类难查的问题。
    """
    connectable = async_engine_from_config(
        _build_engine_config(url),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
        future=True,
    )

    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)

    await connectable.dispose()


def run_migrations_online() -> None:
    """在线模式入口（同步函数，内部驱动异步引擎）。"""
    url = _resolve_url()

    if is_sqlite_url(url):
        # 注册类型降级钩子：必须在建引擎之前，否则编译器已固化
        register_sqlite_type_hooks()
        logger.info(
            "SQLite 模式：已启用类型降级（BigInteger→INTEGER、JSONB→JSON）与 batch 模式"
        )

    logger.info("执行迁移：数据库=%s", masked_url(url))
    asyncio.run(run_async_migrations(url))


# ===========================================================================
# 入口
# ===========================================================================
def _is_autogenerate() -> bool:
    """判断当前是否在跑 autogenerate（rev 命令且带 --autogenerate）。

    用途：本地对 SQLite 做 autogenerate 时先打印一句提示，
    避免使用者误以为「SQLite 也能当真库用」。
    """
    return "--autogenerate" in sys.argv or "-a" in sys.argv


if context.is_offline_mode():
    run_migrations_offline()
else:
    if _is_autogenerate() and is_sqlite_url(_resolve_url()):
        logger.info(
            "提示：正在用 SQLite 作为 autogenerate 的比较基准。"
            "生成的迁移文件仍按模型声明（PostgreSQL 类型）渲染，可直接用于生产；"
            "但 server_default 等会按方言编译，建议用 scripts/gen_migration.py 生成，"
            "它会自动修正三类已知渲染缺陷。"
        )
    run_migrations_online()

# 供外部引用的工具（不参与 Alembic 自身流程）
__all__ = [
    "target_metadata",
    "masked_url",
    "resolve_database_url",
    "do_run_migrations",
    "run_async_migrations",
    "run_migrations_offline",
    "run_migrations_online",
]

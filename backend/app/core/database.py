# 文件路径: backend/app/core/database.py
# 用途: 异步数据库引擎、会话工厂、ORM 基类（DeclarativeBase）与 FastAPI 依赖。
# 依赖: sqlalchemy>=2.0, asyncpg
# 说明: 本模块只依赖 SQLAlchemy，不依赖 FastAPI，便于脚本与定时任务复用。

from __future__ import annotations

import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from sqlalchemy import MetaData, text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase

from app.core.config import get_settings

logger = logging.getLogger(__name__)

settings = get_settings()

# ---------------------------------------------------------------------------
# 约束命名规范：让 Alembic 自动生成的迁移脚本拥有稳定、可预测的约束名，
# 否则 PostgreSQL 会自动生成随机名，导致后续迁移难以 drop/alter。
# ---------------------------------------------------------------------------
NAMING_CONVENTION: dict[str, str] = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class Base(DeclarativeBase):
    """所有 ORM 模型的基类（SQLAlchemy 2.0 风格）。

    子类使用 Mapped[...] + mapped_column(...) 声明字段，例如：

        class User(Base):
            __tablename__ = "users"
            id: Mapped[int] = mapped_column(primary_key=True)

    注意：本类只提供 metadata 与命名规范，不定义任何业务字段。
    公共字段（id / created_at / updated_at）放在 app/models/base.py 的 Mixin 中。
    """

    metadata = MetaData(naming_convention=NAMING_CONVENTION)

    def __repr__(self) -> str:  # pragma: no cover - 仅用于调试输出
        pk = getattr(self, "id", None)
        return f"<{type(self).__name__} id={pk}>"


# ---------------------------------------------------------------------------
# 异步引擎（asyncpg 驱动）
# ---------------------------------------------------------------------------
# 【connect_args / pool_timeout 为什么必须设】
#   实测：连一个「丢包不回 RST」的地址（如 Docker 未就绪、防火墙丢包、
#   主机名解析到不存在的地址）时，asyncpg **默认要等 21 秒**才报错
#   （OSError WinError 121），更长的情况可达 60s。而 tick 间隔只有 500ms，
#   这会让 tick 任务持续不结束，转而触发 APScheduler 的 max_instances=1 保护，
#   日志被 maximum number of running instances reached 刷屏。
#   加上下面两个超时后，失败变为 2s（实测），配合 core/db_guard.py 的熔断彻底解决。
engine: AsyncEngine = create_async_engine(
    settings.DATABASE_URL,
    echo=settings.DB_ECHO,
    pool_pre_ping=True,  # 取连接前先探活，避免拿到已被服务端关闭的连接
    pool_size=settings.DB_POOL_SIZE,
    max_overflow=settings.DB_MAX_OVERFLOW,
    pool_recycle=settings.DB_POOL_RECYCLE,
    # 从池中取连接的最长等待（默认 30s 对 500ms 的 tick 太长）
    pool_timeout=settings.DB_POOL_TIMEOUT_S,
    # asyncpg 连接超时：让驱动自己快速失败，而不是让调用方干等
    connect_args={
        "timeout": settings.DB_CONNECT_TIMEOUT_S,
        # 注：command_timeout 故意**不设** —— 它限制的是单条 SQL 的执行时长，
        # 若设成 2s，日后跑大查询/迁移会莫名失败。单条命令的耗时由
        # db_guard.run_db_task 在**任务层面**兜底（更精准，且不会误伤运维查询）。
    },
    future=True,
)

# async_sessionmaker：expire_on_commit=False 便于 commit 之后继续读取对象属性，
# autoflush=False 避免意外的隐式 flush 干扰业务逻辑。
AsyncSessionLocal: async_sessionmaker[AsyncSession] = async_sessionmaker(
    bind=engine,
    class_=AsyncSession,
    expire_on_commit=False,
    autoflush=False,
)


async def get_session() -> AsyncGenerator[AsyncSession, None]:
    """FastAPI 依赖：每个请求一个会话。

    这里只负责 rollback 与 close；事务提交由 service 层显式 commit，
    避免请求结束时的隐式提交掩盖业务错误。
    """
    async with AsyncSessionLocal() as session:
        try:
            yield session
        except Exception:
            await session.rollback()
            raise
        finally:
            await session.close()


@asynccontextmanager
async def session_scope() -> AsyncGenerator[AsyncSession, None]:
    """非请求场景（定时任务、初始化脚本）使用的事务作用域：正常退出自动提交。"""
    async with AsyncSessionLocal() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise
        finally:
            await session.close()


async def ping_database() -> bool:
    """数据库探活，供应用启动与健康检查使用。

    失败时记 **WARNING** 而非 ERROR：DB 不可用是「已知且有应对」的降级状态
    （由 core/db_guard.py 熔断、/health 反映），而 /health 可能被平台每几秒轮询，
    若每次失败都记 ERROR，会持续刷屏并触发「错误率」误告警。
    """
    try:
        async with engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
        return True
    except Exception as exc:  # noqa: BLE001 - 健康检查必须吞掉所有异常
        logger.warning("数据库探活失败: %s", exc)
        return False


async def dispose_engine() -> None:
    """应用关闭时释放连接池。"""
    await engine.dispose()
    logger.info("数据库连接池已释放")

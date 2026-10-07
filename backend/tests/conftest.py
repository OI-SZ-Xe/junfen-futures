# 文件路径: backend/tests/conftest.py
# 用途: pytest 全局夹具 —— 让测试跑在「内存 SQLite」上，无需真实 PostgreSQL。
#
# 设计说明
# ------------------------------------------------------------------
# 1) 为什么要重定向 sys.path：
#    pytest 的 rootdir 是 backend/，但测试模块 import 的是 app.*。
#    pyproject.toml 里已配置 pythonpath = ["."]，这里再兜一层，
#    确保直接 `pytest tests/test_x.py` 单跑某个文件时也能找到 app 包。
#
# 2) 为什么把 BigInteger 编译成 INTEGER（仅对 SQLite）：
#    SQLite 只有「INTEGER PRIMARY KEY」才会自动分配 rowid。
#    模型里主键是 BigInteger（对应 PostgreSQL 的 BIGSERIAL），
#    在 SQLite 上会被渲染成 BIGINT PRIMARY KEY —— 它不是 rowid 别名，
#    插入时 id 为 NULL 会直接违反 NOT NULL 约束。
#    这里注册一个「只对 sqlite 方言生效」的编译钩子把它降级为 INTEGER，
#    **不修改任何模型代码**，只在测试环境生效。
#
# 3) 为什么只建部分表：
#    channels / achievements / channel_events / audit_logs 使用了 PostgreSQL 专属的
#    JSONB 类型，SQLite 无法建表。交易三件套用不到它们，因此显式列出所需表。
#    这些表对 channels 的外键在 SQLite 默认（未开启 foreign_keys PRAGMA）下不校验，
#    测试里 channel_id 统一为 None，不影响任何断言。
#
# 4) 为什么用 StaticPool：
#    ":memory:" 数据库的生命周期绑定在单条连接上。
#    若用默认连接池，每个新连接都会看到一个**空库**。
#    StaticPool 复用同一条连接，保证建表与后续查询看到同一个内存库。

from __future__ import annotations

import sys
from pathlib import Path

import pytest
import pytest_asyncio
from sqlalchemy import BigInteger
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.pool import StaticPool

# ---- 1. 让 `import app.*` 可用 ----
BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from app.core.database import Base  # noqa: E402
from app.models.loan import Loan  # noqa: E402
from app.models.order import Order  # noqa: E402
from app.models.position import Position  # noqa: E402
from app.models.rooftop import RooftopRecord  # noqa: E402
from app.models.settlement import Settlement  # noqa: E402
from app.models.trade import Trade  # noqa: E402
from app.models.user import User  # noqa: E402
from app.services.position import clear_price_cache  # noqa: E402


# ---- 2. BigInteger → INTEGER（仅 SQLite 方言）----
@compiles(BigInteger, "sqlite")
def _compile_bigint_on_sqlite(type_, compiler, **kw):  # noqa: ANN001, ARG001
    """让 SQLite 上的 BigInteger 主键退化为 INTEGER，从而获得 rowid 自增能力。"""
    return "INTEGER"


# ---- 3. 需要建的表（避开 JSONB 表）----
SQLITE_TABLES = [
    User.__table__,
    Order.__table__,
    Trade.__table__,
    Position.__table__,
    Settlement.__table__,
    Loan.__table__,
    RooftopRecord.__table__,
]


@pytest_asyncio.fixture
async def engine():
    """每个用例一个全新的内存 SQLite 引擎（用例之间完全隔离）。"""
    test_engine = create_async_engine(
        "sqlite+aiosqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
        future=True,
    )
    async with test_engine.begin() as conn:
        # 只建交易相关表，顺序由 SQLAlchemy 按外键依赖自动排序
        await conn.run_sync(lambda sync_conn: Base.metadata.create_all(sync_conn, tables=SQLITE_TABLES))
    try:
        yield test_engine
    finally:
        await test_engine.dispose()


@pytest_asyncio.fixture
async def session(engine) -> AsyncSession:  # noqa: ANN001
    """一个可用的 AsyncSession。

    与生产配置保持一致：expire_on_commit=False、autoflush=False。
    用例结束后统一 rollback（内存库随后即被销毁，仅作显式收尾）。
    """
    maker = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False, autoflush=False)
    async with maker() as async_session:
        try:
            yield async_session
        finally:
            await async_session.rollback()


@pytest.fixture(autouse=True)
def _isolate_price_cache():
    """每个用例前后都清空价格缓存。

    get_current_price() 用的是**进程级**缓存（见 services/position.py），
    若不清理，前一个用例写入的价格会泄漏到后一个用例，导致难以定位的偶发失败。
    """
    clear_price_cache()
    yield
    clear_price_cache()

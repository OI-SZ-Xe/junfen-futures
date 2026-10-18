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
# 3) 为什么建这些表：
#    channels / achievements / channel_events / audit_logs 等表使用了 PostgreSQL 专属的
#    JSONB 类型，需要先注册「JSONB → JSON」的类型降级钩子（见下方）。
#    钩子统一放在 app/core/sqlite_compat.py，与 alembic/env.py 共用同一套实现。
#
# 4) 为什么用 StaticPool：
#    ":memory:" 数据库的生命周期绑定在单条连接上。
#    若用默认连接池，每个新连接都会看到一个**空库**。
#    StaticPool 复用同一条连接，保证建表与后续查询看到同一个内存库。

from __future__ import annotations

import sys
from pathlib import Path

import fakeredis.aioredis as fake_aioredis
import httpx
import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

# ---- 1. 让 `import app.*` 可用 ----
BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from app.core.database import Base  # noqa: E402
from app.core.sqlite_compat import register_sqlite_type_hooks  # noqa: E402
from app.models.achievement import Achievement, UserAchievement  # noqa: E402
from app.models.audit import AuditLog  # noqa: E402
from app.models.channel import Channel, ChannelAccount, ChannelMember  # noqa: E402
from app.models.director_application import DirectorApplication  # noqa: E402
from app.models.director_log import DirectorLog  # noqa: E402
from app.models.loan import Loan  # noqa: E402
from app.models.news import News  # noqa: E402
from app.models.order import Order  # noqa: E402
from app.models.position import Position  # noqa: E402
from app.models.rooftop import RooftopRecord  # noqa: E402
from app.models.settlement import Settlement  # noqa: E402
from app.models.strategy import Strategy, StrategyLog, StrategyUnlock  # noqa: E402
from app.models.tick import Tick  # noqa: E402
from app.models.trade import Trade  # noqa: E402
from app.models.user import User  # noqa: E402
from app.services.position import clear_price_cache  # noqa: E402


# ---- 2. 注册「仅对 SQLite 生效」的类型降级钩子 ----
#   BigInteger → INTEGER（让主键获得 rowid 自增能力）
#   JSONB      → JSON    （SQLite 没有 JSONB）
# 与 alembic/env.py 用**同一份实现**（app/core/sqlite_compat.py），
# 保证「create_all」与「alembic upgrade」两条建表路径产出一致的 schema
# —— 这一点由 tests/test_migration.py::TestSchemaParity 守护。
register_sqlite_type_hooks()


# ---- 3. 需要建的表 ----
# 包含成就与审计表：trade / position / liquidation / loan 的写路径末尾都会调
# services.achievement 判定成就（会查 achievements / user_achievements），
# 而这些钩子对**所有**交易类测试生效 —— 不建表就会报 no such table。
SQLITE_TABLES = [
    User.__table__,
    Order.__table__,
    Trade.__table__,
    Position.__table__,
    Settlement.__table__,
    Loan.__table__,
    RooftopRecord.__table__,
    Achievement.__table__,
    UserAchievement.__table__,
    AuditLog.__table__,
    DirectorLog.__table__,
    Channel.__table__,
    ChannelMember.__table__,
    # ★ 频道钱包（channel_accounts）——「频道资金独立」改造新增的表。
    #   不加它的话，任何走 wallet.get_balance/add_balance 的测试
    #   在频道域下都会报 `no such table: channel_accounts`。
    #   ⚠️ 这张表在**所有**频道交易/巡检路径上都会被访问（交易、强平、分红），
    #      因此它不是“某个测试专用”，而是与 Channel 同级的必需品。
    ChannelAccount.__table__,
    News.__table__,
    # 导演申请与审批历史（api/admin.py 的申请 / 审批 / 列表接口都要读它）
    DirectorApplication.__table__,
    # ★ 行情 tick 历史（ticks）——「ticks 表保留策略」新增的清理任务要用它。
    #   这张表**只写不读**（K 线走 Redis，见 tasks/cleanup_task.py 的说明），
    #   但清理任务（DELETE + COUNT）必须能建表才能测。
    Tick.__table__,
    # ★ AI 量化策略的三张表（2026-10-16）。
    #   不加的话，任何走过策略的测试都会报 `no such table: strategies` 而无法定位；
    #   更阴的是：trade.place_order 新增了 strategy_id 外键列，
    #   **即使不跑策略**，只要建了 positions 表而没建 strategies 表，
    #   SQLite 会在插入时校验外键（若开了 PRAGMA foreign_keys）而失败 ——
    #   因此这三张表对所有交易类用例都是必需品。
    Strategy.__table__,
    StrategyUnlock.__table__,
    StrategyLog.__table__,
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


@pytest_asyncio.fixture
async def session_factory(engine):  # noqa: ANN001
    """会话工厂（API 测试用：每个请求由一个独立会话处理）。"""
    return async_sessionmaker(
        bind=engine, class_=AsyncSession, expire_on_commit=False, autoflush=False
    )


# ===========================================================================
# API 测试夹具：httpx.AsyncClient + 内存 SQLite + fakeredis
# ===========================================================================
@pytest_asyncio.fixture
async def fake_redis(monkeypatch):  # noqa: ANN001
    """内存版 Redis，替换掉进程级真实客户端。

    要同时替换两处：
      1) app.core.redis.get_redis_client ——依赖注入 get_redis 用它
      2) app.services.market.get_redis_client ——行情模块直接调它（不经过依赖注入）
    只替换一处会出现「登录锁定走 fakeredis、但行情写到真实 Redis」的错配。
    """
    client = fake_aioredis.FakeRedis(decode_responses=True)
    monkeypatch.setattr("app.core.redis._redis_client", client)
    monkeypatch.setattr("app.services.market.get_redis_client", lambda: client)
    try:
        yield client
    finally:
        await client.aclose()


@pytest_asyncio.fixture
async def client(engine, session_factory, fake_redis):  # noqa: ANN001, ARG001
    """FastAPI 测试客户端（**不启动真实服务器**）。

    关键点：
      · httpx.ASGITransport 直接调用 ASGI 应用，不监听端口
      · ASGITransport **不会触发 lifespan**，因此 main.py 里的调度器不会启动
        —— 这正合期望：单测不该有后台任务偷改数据库
      · 用 dependency_overrides 把 get_db / get_redis 指向测试资源，
        不改任何生产代码

    每个请求用一个新会话（与生产一致）；写接口自己 commit，
    因此测试里通过 API 创建的数据，随后用 session 夹具能查到。
    """
    from app.api.deps import get_db, get_redis_dep
    from app.main import app

    async def _override_get_db():
        async with session_factory() as async_session:
            try:
                yield async_session
            except Exception:
                await async_session.rollback()
                raise

    async def _override_get_redis():
        # 与 core.redis.get_redis 语义一致：yield 共享客户端，不关闭
        yield fake_redis

    app.dependency_overrides[get_db] = _override_get_db
    app.dependency_overrides[get_redis_dep] = _override_get_redis

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as async_client:
        try:
            yield async_client
        finally:
            app.dependency_overrides.clear()


# ===========================================================================
# 便捷工具夹具
# ===========================================================================
@pytest_asyncio.fixture
async def make_user(client):  # noqa: ANN001
    """通过 API 注册并登录，返回 (用户信息 dict, 带令牌的请求头 dict)。

    用法：
        user, headers = await make_user("alice")
        resp = await client.get("/api/auth/me", headers=headers)
    """

    async def _make(username: str, password: str = "pass123456") -> tuple[dict, dict]:
        resp = await client.post(
            "/api/auth/register",
            json={"username": username, "password": password},
        )
        assert resp.status_code == 201, f"注册失败: {resp.status_code} {resp.text}"
        data = resp.json()
        headers = {"Authorization": f"Bearer {data['access_token']}"}
        return data["user"], headers

    return _make


@pytest.fixture(autouse=True)
def _isolate_price_cache():
    """每个用例前后都清空价格缓存。

    get_current_price() 用的是**进程级**缓存（见 services/position.py），
    若不清理，前一个用例写入的价格会泄漏到后一个用例，导致难以定位的偶发失败。
    """
    clear_price_cache()
    yield
    clear_price_cache()


@pytest.fixture(autouse=True)
def _isolate_circuit_breakers():
    """每个用例前后重置 DB / Redis 两个熔断器。

    ★ 为什么必须全局做（而不只在 test_tasks_degraded.py 里做）：
      熔断状态是**进程级**的。test_tasks_degraded.py 会故意把 Redis 熔断打开，
      若不在每个用例前重置，后续文件（如 test_market.py）的所有 Redis 断言
      都会因为「熔断中直接被跳过」而失败 —— 且失败信息完全不指向真因。
      放在 conftest 里才是可靠的隔离。
    """
    from app.core.db_guard import reset_db_guard
    from app.core.redis_guard import reset_redis_guard

    reset_db_guard()
    reset_redis_guard()
    yield
    reset_db_guard()
    reset_redis_guard()


@pytest.fixture(autouse=True)
def _isolate_achievement_warnings():
    """每个用例前后重置成就模块的进程级告警状态。

    与熔断器同理：achievement.py 用「一次性告警」避免刷屏
    （如「定义未灌库」/「未知 trigger.type」），但那是**进程级**标记。
    若不重置，「第一个用例触发了告警」会导致「后续断言 caplog 的用例收不到告警」
    —— 这类失败看起来完全不指向真因。
    """
    from app.services.achievement import reset_achievement_state

    reset_achievement_state()
    yield
    reset_achievement_state()


@pytest.fixture(autouse=True)
def _isolate_channel_engines():
    """每个用例前后清空频道引擎注册表。

    ★ 为什么必须全局做（与熔断器完全同类的问题）：
      注册表（services/channel_engine._REGISTRY）是**进程级**字典。
      若某个用例创建了频道 1 的引擎，后续用例里「频道 1」就带着上一条用例
      设定的价格与状态，断言会莫名其妙地失败；更糟的是它**看起来像通过**
      （导演改价 8.00 成功了，因为上一个用例已经把价改成 8.00 了）。
      放 conftest 里才能保证真正的隔离。
    """
    from app.services import channel_engine

    channel_engine.reset_registry()
    yield
    channel_engine.reset_registry()
    # 频道价格镜像也一并清（它挂在 market 里，不会被注册表清理带动）
    from app.services import market

    market.clear_channel_prices()


# ===========================================================================
# 成就相关夹具
# ===========================================================================
@pytest_asyncio.fixture
async def seed_achievements(session):
    """把 app/constants.py 里的 42 条成就定义灌入当前会话。

    为什么需要：achievement 判定按 code 去 achievements 表换 id
    （解锁记录存的是 achievement_id 外键）。不灌定义的话，
    判定会被跳过并打一条「未灌库」告警 —— 那是**正确行为**，
    但测「解锁」时就什么都解不开。

    :return: 已灌入的 code 集合
    """
    from app.constants import ACHIEVEMENTS
    from app.models.achievement import Achievement

    for spec in ACHIEVEMENTS:
        session.add(
            Achievement(
                code=spec.code,
                name=spec.name,
                description=spec.description,
                trigger=dict(spec.trigger),
                hidden=spec.hidden,
            )
        )
    await session.flush()
    return {spec.code for spec in ACHIEVEMENTS}

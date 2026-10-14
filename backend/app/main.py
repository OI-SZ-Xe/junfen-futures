# 文件路径: backend/app/main.py
# 用途: FastAPI 应用入口 —— 中间件、路由、异常处理器、lifespan（Redis + 调度器）、健康检查。
#
# 启动方式（开发）
# ------------------------------------------------------------------
#   cd backend
#   uvicorn app.main:app --reload --host 0.0.0.0 --port 8000
#   然后打开 http://localhost:8000/docs 直接测试所有接口（Swagger UI）。
#
# 设计说明
# ------------------------------------------------------------------
# 【lifespan 做什么】
#   启动：配置日志 → 探活数据库 → 探活 Redis → 把 Redis 里的最新行情刷进内存镜像
#        → 启动 APScheduler（4 个后台任务）
#   关闭：停调度器 → 关 Redis 连接池 → 释放数据库连接池
#
# 【启动失败策略：开发宽松、生产严格】
#   数据库/Redis 不可用时：
#     · 开发环境 → 只记 warning，服务照常启动（这样只装了 Python、没起 Docker
#       的同学也能打开 /docs 看接口；行情/交易接口会在调用时各自报错）
#     · 生产环境 → 直接抛异常，让容器启动失败（Railway 会重试并不会把坏实例挂上流量）
#   这个「宽松/严格」的开关就是 settings.is_production，不引入新配置项。
#
# 【为什么调度器可以用开关关掉】
#   ENABLE_SCHEDULER=false 时不起后台任务。用途：
#     1) 测试：单元测试不应在后台偷偷改数据库
#     2) 多实例部署：把「行情推进」收敛到单个实例，避免多个副本各跑一个 500ms
#        定时器导致价格被重复推进（分布式锁之外的简单解法）
#
# 【CORS】
#   允许的来源全部来自 settings.CORS_ORIGINS（逗号分隔或 JSON 数组），
#   绝不写 "*"。开启 allow_credentials 后按 CORS 规范来源不能为通配符，
#   因此这里保持「显式白名单」是唯一正确做法。

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, Dict

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api.router import api_router
from app.core.config import get_settings
from app.core.database import dispose_engine, ping_database
from app.core.db_guard import db_guard_snapshot, mark_db_available, mark_db_unavailable
from app.core.exceptions import register_exception_handlers
from app.core.logging import RequestIdMiddleware, get_logger, setup_logging
from app.core.redis import close_redis, ping_redis
from app.core.redis_guard import (
    mark_redis_available,
    mark_redis_unavailable,
    redis_guard_snapshot,
)
from app.services import market
from app.ws import get_router_paths, get_routers
from app.ws.manager import manager as ws_manager

settings = get_settings()

# 日志必须在应用创建前配置好，否则早期日志会走 uvicorn 的默认格式
setup_logging()
logger = get_logger(__name__)

__all__ = ["app", "create_app", "lifespan"]


# ===========================================================================
# lifespan
# ===========================================================================
@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """应用启动与关闭的统一入口。"""
    await _on_startup()
    try:
        yield
    finally:
        await _on_shutdown()


async def _on_startup() -> None:
    """启动流程（顺序很重要：先探活依赖，再刷行情，最后起调度器）。"""
    logger.info(
        "启动 %s | env=%s | debug=%s | api_prefix=%s",
        settings.APP_NAME,
        settings.APP_ENV,
        settings.DEBUG,
        settings.API_PREFIX,
    )

    # ---- 1. 数据库探活 ----
    # 探活失败（开发环境）时**立即标记熔断**：这样从第一个 tick 开始，
    # 撮合/巡检/落库就都是零开销跳过，而不是每个 tick 先卡 2 秒再失败。
    # （启用引擎 connect_args timeout 后，这里探测失败本身也只需 ~2s，不再等 21s+）
    db_ok = await ping_database()
    if not db_ok:
        mark_db_unavailable(RuntimeError("启动探活失败：数据库不可达"))
        _handle_dependency_failure("数据库", settings.database_url_masked)
    else:
        mark_db_available(reason="startup-probe")

    # ---- 2. Redis 探活 ----
    # 与 DB 同理：探活失败立即标记熔断，后续 tick 写 Redis 零开销跳过。
    # （redis 客户端已设 socket 超时 + 关重试，探测失败本身也从 4.1s 降到 ~2s）
    redis_ok = await ping_redis()
    if not redis_ok:
        mark_redis_unavailable(RuntimeError("启动探活失败：Redis 不可达"))
        _handle_dependency_failure("Redis", settings.redis_url_masked)
    else:
        mark_redis_available(reason="startup-probe")

    # ---- 2.5 ★ 分数上限保护参数（2026-10-13）----
    # 为什么放在这里（而不是模块导入时）：
    #   · 参数来自 .env（由 pydantic 读入），必须等 settings 就绪；
    #   · 放在启动流程里，越界参数会让**启动失败**（而不是静默用默认值跑起来）。
    #   ★ 它只写四个模块级 Decimal，不碰数据库/Redis，因此放在探活之前。
    try:
        from app.services.score_config import apply_score_settings

        apply_score_settings()
    except Exception as exc:  # noqa: BLE001
        # 参数写错属于部署错误：生产直接启动失败，避免“带着错误的上限静默运行”
        logger.exception("分数上限参数注入失败: %s", exc)
        if settings.is_production:
            raise
        logger.warning("开发环境继续运行（将使用代码内置的默认上限参数）")

    # ---- 2.6 ★ 行情熔断参数 + 状态恢复（2026-10-13）----
    # 参数与分数上限保护同理：从 .env 读入并校验，越界就让**启动失败**。
    try:
        from app.services.market_circuit import (
            GLOBAL_SCOPE,
            load_scopes_from_redis,
            load_settings_into_circuit,
        )

        params = load_settings_into_circuit()
        logger.info(
            "行情熔断已启用：窗口 %ds / 阈值 %s%% / 锁定 %ds",
            params.window_s,
            float(params.pct) * 100,
            params.lock_s,
        )
        # ★ 恢复 Mode A（全局）的窗口历史与锁 —— 否则重启后：
        #   · 窗口空着 → 重启后头 5 分钟内的 15% 波动**熔断不了**（静默失效）；
        #   · 之前的锁丢失 → 玩家可以立即在正在崩的科目上加仓。
        #   ⚠️ 频道作用域**不在这里**恢复：频道引擎是按需创建（ensure_engine），
        #      频道注册表在启动时是空的。它们由各自的 tick 任务惰性恢复
        #      （见 tasks/channel_tick_task.py），语义一致且不用扫库。
        #   ⚠️ 失败只警告：熔断坏了不该阻止整个服务启动（行情仍可用）。
        if redis_ok:
            try:
                restored = await load_scopes_from_redis([GLOBAL_SCOPE])
                if restored:
                    logger.info("已从 Redis 恢复 %d 个品种的熔断窗口历史", restored)
            except Exception as exc:  # noqa: BLE001
                logger.warning("恢复熔断状态失败（将从空窗口开始）: %s", exc)
    except Exception as exc:  # noqa: BLE001
        # 参数写错属于部署错误：生产直接启动失败，避免“带着错阈值静默运行”
        logger.exception("行情熔断参数注入失败: %s", exc)
        if settings.is_production:
            raise
        logger.warning("开发环境继续运行（将使用代码内置的默认熔断参数）")

    # ---- 3. 把 Redis 里的最新行情刷进内存镜像 ----
    # 不做这一步的话，进程启动后的一段时间内 get_current_price 会返回「初始价」，
    # 前端会看到价格先从初始值跳变到真实值。
    if redis_ok:
        try:
            refreshed = await market.refresh_from_redis()
            logger.info("已从 Redis 恢复 %d 个品种的最新行情", refreshed)
        except Exception as exc:  # noqa: BLE001 - 行情恢复失败不应阻止启动
            logger.warning("恢复行情失败（将使用初始价起步）: %s", exc)

        # ---- 3.5 ★ 分数（均分 / 总分）同样从 Redis 恢复 ----
        # ⚠️ 这一步**不能省**：价格恢复了而分数没恢复，就会出现
        #    「价格 7.86、均分 81」这种自相矛盾的界面（而且它不报错，
        #      属于 docs/09 S2：数据丢失但没人吵）。
        try:
            restored = await market.refresh_quantities_from_redis()
            logger.info("已从 Redis 恢复 %d 个分数（均分/总分）", restored)
        except Exception as exc:  # noqa: BLE001 - 分数恢复失败不应阻止启动
            logger.warning("恢复分数失败（将使用初始分数起步）: %s", exc)

    # ---- 4. 启动后台调度器 ----
    if not settings.ENABLE_SCHEDULER:
        logger.warning("ENABLE_SCHEDULER=false，已跳过后台任务（tick/事件/分红/计息均不会运行）")
        return

    try:
        # 延迟导入：只有真的要跑调度器时才引入 apscheduler 与全部任务模块，
        # 让单元测试与纯接口调试的启动更轻、依赖更少
        from app.tasks.scheduler import start_scheduler

        scheduler = start_scheduler()
        logger.info("后台调度器已启动，任务数 %d", len(scheduler.get_jobs()))
    except Exception as exc:  # noqa: BLE001
        logger.exception("启动调度器失败: %s", exc)
        if settings.is_production:
            raise
        logger.warning("开发环境继续运行（行情不会自动推进）")


async def _on_shutdown() -> None:
    """关闭流程：先停调度器（防止关库后还有任务在写），再断连接。"""
    logger.info("正在关闭应用……")

    if settings.ENABLE_SCHEDULER:
        try:
            from app.tasks.scheduler import stop_scheduler

            await stop_scheduler()
        except Exception as exc:  # noqa: BLE001 - 关闭阶段不该抛异常
            logger.error("停止调度器失败: %s", exc)

    try:
        await close_redis()
    except Exception as exc:  # noqa: BLE001
        logger.error("关闭 Redis 失败: %s", exc)

    # 关闭所有 WebSocket 连接：让前端立刻知道服务要停了（而不是等心跳超时），
    # 也避免连接对象残留在内存里（测试与热重启时尤其重要）。
    try:
        closed = await ws_manager.close_all(reason="服务重启中")
        if closed:
            logger.info("已关闭 %d 条 WebSocket 连接", closed)
    except Exception as exc:  # noqa: BLE001
        logger.error("关闭 WebSocket 连接失败: %s", exc)

    try:
        await dispose_engine()
    except Exception as exc:  # noqa: BLE001
        logger.error("释放数据库连接池失败: %s", exc)

    logger.info("应用已关闭")


def _handle_dependency_failure(name: str, target: str) -> None:
    """依赖不可用时的处理策略（见文件头说明：开发宽松、生产严格）。"""
    # 中英混排加个空格更易读（"Redis 不可用" 而不是 "Redis不可用"），
    # 中文名（数据库）则不需要
    label = name if not name.isascii() else f"{name} "
    message = f"{label}不可用：{target}"
    if settings.is_production:
        # 生产直接失败，避免坏实例接流量
        raise RuntimeError(message)
    logger.warning("%s（开发环境继续启动；相关接口调用时会报错）", message)


# ===========================================================================
# 应用工厂
# ===========================================================================
def create_app() -> FastAPI:
    """创建并装配 FastAPI 应用。"""
    application = FastAPI(
        title=settings.APP_NAME,
        version="0.1.0",
        description=(
            "均分期货模拟交易系统后端接口。\n\n"
            "⚠️ 本系统全部交易均为模拟，不涉及任何真实资金。\n"
            "本片为虚构创作，所有交易均为模拟，不鼓励任何形式的赌博。"
            "成绩请靠踏实努力获得。"
        ),
        lifespan=lifespan,
        docs_url="/docs",
        redoc_url="/redoc",
        openapi_url="/openapi.json",
    )

    # ---- 中间件 ----
    # 顺序说明：Starlette 的 add_middleware 是「后加的先执行」。
    # RequestIdMiddleware 要最先执行（其余中间件与业务日志都要能拿到 request_id），
    # 所以它最后添加。
    application.add_middleware(
        CORSMiddleware,
        allow_origins=settings.CORS_ORIGINS,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["*"],
        # 让前端能读到 request_id（排查线上问题时把它一起报给我们）
        expose_headers=["X-Request-ID"],
    )
    application.add_middleware(RequestIdMiddleware)

    # ---- 全局异常处理器 ----
    # 必须在路由之前注册：这样连路由匹配阶段的异常也会走统一响应体
    register_exception_handlers(application)

    # ---- 路由 ----
    application.include_router(api_router, prefix=settings.API_PREFIX)

    # ---- WebSocket 路由 ----
    # 三个端点的完整路径已在各自模块内写死（/ws/game、/ws/channel/{id}、/ws/director/{id}），
    # 与设计文档 15.1 的连接地址逐字一致，因此这里不再加 prefix。
    # get_routers() 内部惰性导入，避免 services.broadcast ↔ ws 端点的循环依赖。
    for ws_router in get_routers():
        application.include_router(ws_router)

    # ---- 健康检查与根路径 ----
    _register_health_routes(application)

    logger.info(
        "应用装配完成：CORS 允许来源 %s | WebSocket 端点 %s",
        settings.CORS_ORIGINS or "（空）",
        get_router_paths(settings.WS_PREFIX),
    )
    return application


def _register_health_routes(application: FastAPI) -> None:
    """注册健康检查与根路径。"""

    @application.get("/health", tags=["系统"], summary="健康检查")
    async def health() -> Dict[str, Any]:
        """探活数据库与 Redis，并返回调度器状态。

        ⚠️ 本接口**永远返回 200**，各依赖的状态放在 body 里。
        理由：Railway / Vercel 的健康检查若看到 5xx 会重启或摘掉实例；
        而「Redis 暂时抖动」不应导致整个后端被重启（会引发雪崩式重启循环）。
        是否告警由调用方按 body 里的字段自行决定。
        """
        db_ok = await ping_database()
        redis_ok = await ping_redis()

        # DB 任务守卫状态：能看到是否降级、跳过了多少次、下次重试还有多久
        db_guard = db_guard_snapshot()
        redis_guard = redis_guard_snapshot()

        scheduler_info: Dict[str, Any] = {"enabled": settings.ENABLE_SCHEDULER}
        if settings.ENABLE_SCHEDULER:
            try:
                from app.tasks.scheduler import scheduler_health

                scheduler_info.update(scheduler_health())
            except Exception as exc:  # noqa: BLE001
                scheduler_info["error"] = str(exc)

        # 内存镜像里的品种数：0 表示还没加载过行情（正常情况应是 11）
        price_count = len(market.mirror_snapshot())

        return {
            "status": "ok" if (db_ok and redis_ok) else "degraded",
            "app": settings.APP_NAME,
            "env": settings.APP_ENV,
            "version": "0.1.0",
            "dependencies": {
                "database": "ok" if db_ok else "down",
                "redis": "ok" if redis_ok else "down",
            },
            # DB/Redis 不可用时服务仍可运行（价格引擎与内存镜像自足），故不返回 5xx，
            # 只把降级事实与守卫指标放到 body 里。
            "db_tasks": db_guard,
            "redis_tasks": redis_guard,
            "websocket": ws_manager.stats(),
            "market": {"symbols_loaded": price_count},
            "scheduler": scheduler_info,
        }

    @application.get("/", tags=["系统"], summary="根路径")
    async def root() -> Dict[str, str]:
        """根路径：给出文档与健康检查入口。"""
        return {
            "app": settings.APP_NAME,
            "docs": "/docs",
            "health": "/health",
            "api_prefix": settings.API_PREFIX,
        }


# 模块级应用实例（uvicorn app.main:app）
app = create_app()

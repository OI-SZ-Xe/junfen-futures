# 文件路径: backend/app/core/redis.py
# 用途: Redis 异步连接池、FastAPI 依赖，以及缓存键命名规范。
# 依赖: redis>=5.0（redis.asyncio）
# 说明: decode_responses=True，读写均为 str，避免到处手动 decode。
#       行情缓存、频道状态、排行榜缓存键统一由 RedisKeys 生成，禁止手写字符串。

from __future__ import annotations

import logging
from collections.abc import AsyncGenerator
from typing import Final, Optional

import redis.asyncio as aioredis
from redis.asyncio import Redis
from redis.backoff import NoBackoff
from redis.retry import Retry

from app.core.config import get_settings

logger = logging.getLogger(__name__)

settings = get_settings()

# 进程级单例：Redis 客户端内部自带连接池，无需每个请求新建
_redis_client: Optional[Redis] = None


# ---------------------------------------------------------------------------
# 内部工具
# ---------------------------------------------------------------------------
def _mask_redis_url(url: str) -> str:
    """隐藏 Redis URL 中的密码，供日志输出。"""
    if "//" not in url or "@" not in url:
        return url
    scheme, rest = url.split("//", 1)
    credentials, host = rest.split("@", 1)
    if ":" in credentials:
        user, _password = credentials.split(":", 1)
        credentials = f"{user}:***"
    return f"{scheme}//{credentials}@{host}"


# ---------------------------------------------------------------------------
# 客户端与依赖
# ---------------------------------------------------------------------------
def get_redis_client() -> Redis:
    """获取（惰性创建）全局 Redis 客户端。

    【四个超时/重试参数为什么要显式设置】
    redis-py 默认对连接错误**重试 3 次并指数退避**，且不设连接超时。
    实测本机未启动 Redis 时：
        hset 4.108s / ping 4.104s / pipeline 4.095s  ← 每次操作等 4 秒
    而 tick 间隔只有 500ms，这会直接造成任务堆积与 APScheduler skip 刷屏。
    显式设置后降到 2.0s（实测），再配合 core/redis_guard.py 的熔断（后续零开销跳过）彻底解决。

    :param retry: Retry(NoBackoff(), 0) —— 不重试。
          行情是「下一帧就能重算」的数据，重试毫无收益，只会拖慢失败。
    """
    global _redis_client
    if _redis_client is None:
        _redis_client = aioredis.from_url(
            settings.REDIS_URL,
            encoding="utf-8",
            decode_responses=True,
            max_connections=settings.REDIS_MAX_CONNECTIONS,
            health_check_interval=30,
            socket_keepalive=True,
            # ---- 快速失败（见 docstring）----
            socket_connect_timeout=settings.REDIS_CONNECT_TIMEOUT_S,
            socket_timeout=settings.REDIS_SOCKET_TIMEOUT_S,
            # 关闭自动重试：失败就快失败，由 redis_guard 熔断接管
            retry=Retry(NoBackoff(), 0),
            retry_on_timeout=False,
        )
        logger.info("Redis 连接池已初始化: %s", _mask_redis_url(settings.REDIS_URL))
    return _redis_client


async def get_redis() -> AsyncGenerator[Redis, None]:
    """FastAPI 依赖：注入共享 Redis 客户端。

    注意：此处 **不** 关闭客户端，其生命周期与应用一致（由 close_redis 负责）。
    不要在请求里调用 aclose()，否则会破坏连接池。
    """
    yield get_redis_client()


async def ping_redis() -> bool:
    """Redis 探活，供应用启动与健康检查使用。

    失败时记 **WARNING** 而非 ERROR：Redis 不可用是「已知且有应对」的降级状态
    （由 core/redis_guard.py 熔断、/health 反映），而 /health 可能被平台每几秒轮询，
    若每次失败都记 ERROR，会持续刷屏并触发「错误率」误告警。
    """
    try:
        return bool(await get_redis_client().ping())
    except Exception as exc:  # noqa: BLE001 - 健康检查必须吞掉所有异常
        logger.warning("Redis 探活失败: %s", exc)
        return False


async def close_redis() -> None:
    """应用关闭时释放连接池。"""
    global _redis_client
    if _redis_client is not None:
        await _redis_client.aclose()
        _redis_client = None
        logger.info("Redis 连接池已释放")


# ---------------------------------------------------------------------------
# 缓存键规范
# ---------------------------------------------------------------------------
class RedisKeys:
    """集中管理缓存键，避免字符串散落在各 service 中拼错。

    命名规范：jf:{域}:{标识}[:{子标识}]
    """

    PREFIX: Final[str] = "jf"

    # ---------- 行情 ----------
    @staticmethod
    def market_tick(symbol: str) -> str:
        """单品种最新 tick 快照（Hash：price / ts / change_pct ...）。"""
        return f"jf:tick:{symbol}"

    # ---- 行情熔断：价格历史与锁（2026-10-13） ----
    # 【为什么按 scope 分，而不是按 symbol】
    #   本系统有**两套独立行情空间**：Mode A 全局一份，每个 Mode B/C 频道各一份。
    #   同一个 MAT 在不同空间里是不同的价。不按作用域存的话，
    #   频道 3 的一次插针会把 Mode A 与其余频道一起熔断（跨域误伤）。
    #   scope 取值："global" 或 "ch:{channel_id}"（见 services/market_circuit）。
    #
    # 【为什么一个 scope 一个 Hash，而不是一个 (scope,symbol) 一个键】
    #   · 每 scope 只需 2 个键（历史 / 锁），而不是 11~22 个；
    #   · 恢复时只需 HGETALL，**不需要 SCAN**（SCAN 在生产上是禁忌操作）；
    #   · 有 TTL 的键数量少，键空间更好观察。
    @staticmethod
    def market_price_history(scope: str) -> str:
        """某作用域下各品种的熔断窗口历史（Hash：symbol -> JSON [[ts, price], ...]）。"""
        return f"jf:market:price_history:{scope}"

    @staticmethod
    def market_circuit_locks(scope: str) -> str:
        """某作用域下已熔断品种的解锁时间（Hash：symbol -> lock_until_ms）。

        ★ 用 Hash 而不是每个品种一个键（带 TTL）：锁**专门**会被手动解除，
          空 Hash 可以直接删，而“每人一个键”在手动解锁后要么留一堆空键、
          要么需要 SCAN 才能清干净。
        """
        return f"jf:market:circuit_locks:{scope}"

    @staticmethod
    def market_kline(symbol: str, period: str = "1m") -> str:
        """K 线缓存（List）。"""
        return f"jf:kline:{symbol}:{period}"

    @staticmethod
    def market_latest_prices() -> str:
        """全品种最新价（Hash：symbol -> price），前端首屏一次性拉取。"""
        return "jf:market:prices"

    # ---- 分数状态（均分 / 总分）—— 分数系统改造（2026-10-12） ----
    # 【为什么要单独两个键，而不是塞进 market_latest_prices】
    #   价格是“每 500ms 都在变”的量，分数是“只在考试时变”的量。
    #   混进同一个 Hash 会让“键集 = 11 个品种”这个自洽性校验失效
    #   （将来想校验“均分恰好 8 个科目”就做不到了）。
    @staticmethod
    def market_latest_averages() -> str:
        """全科目**当前均分**（Hash：symbol -> average），8 个科目。"""
        return "jf:market:averages"

    @staticmethod
    def market_latest_class_totals() -> str:
        """全班级**当前平均总分**（Hash：symbol -> total），3 个班级。"""
        return "jf:market:class_totals"

    # ---------- 频道（Mode B / C） ----------
    @staticmethod
    def channel_state(channel_id: int) -> str:
        """频道运行状态（Hash）：模式、是否暂停、导演目标路径等。"""
        return f"jf:channel:{channel_id}:state"

    @staticmethod
    def channel_players(channel_id: int) -> str:
        """频道在线玩家集合（Set of user_id）。"""
        return f"jf:channel:{channel_id}:players"

    @staticmethod
    def channel_price(channel_id: int, symbol: str) -> str:
        """Mode C 下导演手动设定的价格。"""
        return f"jf:channel:{channel_id}:price:{symbol}"

    # ---------- 排行榜 ----------
    @staticmethod
    def leaderboard(scope: str) -> str:
        """排行榜缓存（ZSet）。scope 例如 global / profit / channel:12。"""
        return f"jf:leaderboard:{scope}"

    # ---------- 订单与资产 ----------
    @staticmethod
    def limit_order(symbol: str) -> str:
        """限价单待触发队列（ZSet，score 为到期时间戳，用于 3 分钟过期清理）。"""
        return f"jf:orders:limit:{symbol}"

    @staticmethod
    def user_asset(user_id: int) -> str:
        """用户资产快照，降低高频读取数据库的压力。"""
        return f"jf:user:{user_id}:asset"

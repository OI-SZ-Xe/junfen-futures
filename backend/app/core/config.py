# 文件路径: backend/app/core/config.py
# 用途: 全局配置唯一入口。所有敏感信息与业务参数一律从环境变量读取，禁止硬编码密钥。
# 依赖: pydantic>=2.5, pydantic-settings>=2.2
# 用法: from app.core.config import get_settings; settings = get_settings()

from __future__ import annotations

import json
from functools import lru_cache
from typing import Annotated, List

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# ---------------------------------------------------------------------------
# pydantic-settings >= 2.2 提供 NoDecode：
# 让复杂类型字段跳过内置的 JSON 解码，改由 field_validator 处理
# "http://a:5173,http://b:5173" 这种逗号分隔写法（更符合 .env 书写习惯）。
# ---------------------------------------------------------------------------
try:
    from pydantic_settings import NoDecode

    CorsOriginList = Annotated[List[str], NoDecode]
except ImportError:  # pragma: no cover - 兼容 pydantic-settings < 2.2
    # 旧版本下 CORS_ORIGINS 必须以 JSON 数组形式写入环境变量
    CorsOriginList = List[str]  # type: ignore[misc,assignment]

# 默认占位密钥：仅供本地开发，生产环境必须在 .env 中覆盖
DEFAULT_JWT_SECRET = "change_me_in_env"

# 视为生产环境的环境标识
PRODUCTION_ENVS = {"production", "prod"}


class Settings(BaseSettings):
    """应用配置对象。字段名即环境变量名（大小写不敏感）。"""

    model_config = SettingsConfigDict(
        env_file=(".env", "../.env"),  # 同时支持 backend/.env 与仓库根目录 .env
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",  # 忽略未声明的变量（例如前端 VITE_* 与部署用变量）
    )

    # ==================== 应用基础 ====================
    APP_NAME: str = "均分期货模拟交易系统"
    APP_ENV: str = "development"
    DEBUG: bool = True
    API_PREFIX: str = "/api"
    WS_PREFIX: str = "/ws"

    # 是否启用后台调度器（tick / 事件 / 分红 / 计息）
    #   true  → 单实例部署（含本地开发）的默认值，行情会自动推进
    #   false → 用于：① 单元测试（不让后台任务偷改数据库）
    #                    ② 多副本部署（只让其中一个副本跑行情，避免价格被重复推进）
    #   这是本轮接入 main.py lifespan 时新增的开关，不改变任何业务规则。
    ENABLE_SCHEDULER: bool = True

    # ==================== 基础设施：PostgreSQL ====================
    DATABASE_URL: str = (
        "postgresql+asyncpg://jf:jf_dev_password@localhost:5432/jf_market"
    )
    DB_ECHO: bool = False  # 是否打印 SQL（开发排查用）
    DB_POOL_SIZE: int = Field(default=10, ge=1)
    DB_MAX_OVERFLOW: int = Field(default=20, ge=0)
    DB_POOL_RECYCLE: int = Field(default=1800, ge=-1)  # 秒，防止连接被中间件掐断

    # ==================== 基础设施：Redis ====================
    REDIS_URL: str = "redis://localhost:6379/0"
    REDIS_MAX_CONNECTIONS: int = Field(default=50, ge=1)

    # ==================== 认证与令牌 ====================
    JWT_SECRET: str = DEFAULT_JWT_SECRET
    JWT_ALGORITHM: str = "HS256"
    # access token：默认 7 天
    JWT_EXPIRE_MINUTES: int = Field(default=7 * 24 * 60, gt=0)
    # refresh token：默认 30 天
    JWT_REFRESH_EXPIRE_MINUTES: int = Field(default=30 * 24 * 60, gt=0)

    # ==================== 超级导演（仅此一个，硬编码于环境变量） ====================
    SUPER_DIRECTOR_USERNAME: str = "superdirector"
    SUPER_DIRECTOR_PASSWORD: str = ""

    # ==================== 跨域 ====================
    # 逗号分隔或 JSON 数组，例如 http://localhost:5173,https://xxx.vercel.app
    CORS_ORIGINS: CorsOriginList = Field(
        default_factory=lambda: [
            "http://localhost:5173",
            "http://127.0.0.1:5173",
        ]
    )

    # ==================== 业务参数（已确认规则） ====================
    # ---- 价格引擎 ----
    # tick 间隔 500ms
    TICK_INTERVAL_MS: int = Field(default=500, ge=50, le=5 * 60 * 1000)

    # ---- 交易 ----
    # 手续费 0.01%，按成交金额，开平各收一次
    FEE_RATE: float = Field(default=0.0001, ge=0, le=0.1)
    # 初始资金 100000 虚拟币
    INITIAL_BALANCE: float = Field(default=100000, gt=0)
    # 爆仓线：保证金率 ≤ 0.5%
    MAINTENANCE_MARGIN: float = Field(default=0.005, ge=0, le=1)

    # ---- 贷款 ----
    # 最高借款 200000
    LOAN_MAX: float = Field(default=200000, ge=0)
    # 每期 5% 单利
    LOAN_INTEREST_RATE: float = Field(default=0.05, ge=0, le=1)
    # 计息周期 30 秒
    LOAN_INTEREST_INTERVAL_S: int = Field(default=30, gt=0)
    # 大额借款阈值：超过该金额必须限时还清
    LOAN_DUE_THRESHOLD: float = Field(default=100000, ge=0)
    # 大额借款必须 1 小时内还清
    LOAN_DUE_SECONDS: int = Field(default=3600, gt=0)

    # ==================== 校验器 ====================
    @field_validator("CORS_ORIGINS", mode="before")
    @classmethod
    def _parse_cors_origins(cls, value: object) -> List[str]:
        """把 CORS_ORIGINS 从逗号分隔字符串 / JSON 数组统一解析为 list[str]。"""
        if value is None:
            return []
        if isinstance(value, str):
            text = value.strip()
            if not text:
                return []
            # 兼容 JSON 数组写法：["http://a", "http://b"]
            if text.startswith("["):
                parsed = json.loads(text)
                if not isinstance(parsed, list):
                    raise ValueError("CORS_ORIGINS 的 JSON 形式必须是数组")
                return [str(item).strip() for item in parsed if str(item).strip()]
            return [item.strip() for item in text.split(",") if item.strip()]
        if isinstance(value, (list, tuple, set, frozenset)):
            return [str(item).strip() for item in value if str(item).strip()]
        raise ValueError("CORS_ORIGINS 只能是逗号分隔字符串或 JSON 数组")

    @field_validator("JWT_ALGORITHM")
    @classmethod
    def _check_jwt_algorithm(cls, value: str) -> str:
        """仅允许 HMAC 系列算法，避免误配 none / 非对称算法导致验签失效。"""
        allowed = {"HS256", "HS384", "HS512"}
        algorithm = value.strip().upper()
        if algorithm not in allowed:
            raise ValueError(f"JWT_ALGORITHM 仅支持 {sorted(allowed)}，当前为 {value!r}")
        return algorithm

    @model_validator(mode="after")
    def _check_production_safety(self) -> "Settings":
        """生产环境强制安全约束，避免带着开发默认值上线。"""
        if self.is_production:
            if not self.JWT_SECRET or self.JWT_SECRET == DEFAULT_JWT_SECRET:
                raise ValueError("生产环境必须通过 JWT_SECRET 设置独立密钥")
            if len(self.JWT_SECRET) < 32:
                raise ValueError("生产环境的 JWT_SECRET 长度必须不少于 32 个字符")
            if not self.SUPER_DIRECTOR_PASSWORD:
                raise ValueError("生产环境必须设置 SUPER_DIRECTOR_PASSWORD")
            if self.DEBUG:
                raise ValueError("生产环境必须将 DEBUG 置为 false")
        return self

    # ==================== 便捷属性 ====================
    @property
    def is_production(self) -> bool:
        """是否为生产环境。"""
        return self.APP_ENV.strip().lower() in PRODUCTION_ENVS

    @property
    def is_development(self) -> bool:
        """是否为开发环境。"""
        return not self.is_production

    @property
    def jwt_expire_seconds(self) -> int:
        """access token 有效秒数。"""
        return self.JWT_EXPIRE_MINUTES * 60

    @property
    def jwt_refresh_expire_seconds(self) -> int:
        """refresh token 有效秒数。"""
        return self.JWT_REFRESH_EXPIRE_MINUTES * 60

    @property
    def database_url_masked(self) -> str:
        """打码后的数据库连接串，供日志输出，避免泄露密码。"""
        return _mask_url_credentials(self.DATABASE_URL)

    @property
    def redis_url_masked(self) -> str:
        """打码后的 Redis 连接串，供日志输出。"""
        return _mask_url_credentials(self.REDIS_URL)


def _mask_url_credentials(url: str) -> str:
    """把 URL 中的密码替换为 ***，例如 postgresql+asyncpg://jf:***@host:5432/db。"""
    if "//" not in url or "@" not in url:
        return url
    scheme, rest = url.split("//", 1)
    credentials, host = rest.split("@", 1)
    if ":" in credentials:
        user, _password = credentials.split(":", 1)
        credentials = f"{user}:***"
    return f"{scheme}//{credentials}@{host}"


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """进程内缓存的配置单例。

    测试中修改环境变量后，请调用 reset_settings_cache() 再重新获取。
    """
    return Settings()


def reset_settings_cache() -> None:
    """清空配置缓存（供单元测试使用）。"""
    get_settings.cache_clear()


# 便捷单例：from app.core.config import settings
settings = get_settings()

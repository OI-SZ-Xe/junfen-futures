# 文件路径: backend/app/core/logging.py
# 用途: 结构化日志配置（开发可读 / 生产 JSON），并统一注入 request_id。
# 依赖: 标准库 logging
# 用法: 在 main.py 最早期调用 setup_logging()，其余模块用 get_logger(__name__)

from __future__ import annotations

import json
import logging
import os
import sys
import uuid
from contextvars import ContextVar, Token
from datetime import datetime, timezone
from typing import Any, Dict, Final, Optional

from app.core.config import get_settings

# 请求 ID 响应头名称（前后端约定）
REQUEST_ID_HEADER: Final[str] = "X-Request-ID"

# 每个请求 / 每个异步任务独立，借助 contextvars 天然隔离协程，避免串号
_request_id_ctx: ContextVar[str] = ContextVar("request_id", default="-")

# LogRecord 的内置字段，用于挑出用户通过 extra= 传入的自定义字段
_RESERVED_LOG_RECORD_KEYS: Final[frozenset[str]] = frozenset(
    {
        "name", "msg", "args", "levelname", "levelno", "pathname", "filename",
        "module", "exc_info", "exc_text", "stack_info", "lineno", "funcName",
        "created", "msecs", "relativeCreated", "thread", "threadName",
        "processName", "process", "taskName", "message", "asctime", "request_id",
    }
)

logger = logging.getLogger(__name__)


# ===========================================================================
# request_id 上下文
# ===========================================================================
def new_request_id() -> str:
    """生成一个新的 request_id（32 位 hex）。"""
    return uuid.uuid4().hex


def bind_request_id(request_id: Optional[str] = None) -> str:
    """把 request_id 绑定到当前协程上下文，返回最终使用的值。"""
    resolved = request_id or new_request_id()
    _request_id_ctx.set(resolved)
    return resolved


def get_request_id() -> str:
    """读取当前协程的 request_id（未绑定返回 "-"）。"""
    return _request_id_ctx.get()


def reset_request_id(token: Token[str]) -> None:
    """还原上下文（配合 bind_request_id 使用，避免协程复用导致串号）。"""
    _request_id_ctx.reset(token)


class RequestIdFilter(logging.Filter):
    """把当前协程的 request_id 注入每条日志记录。"""

    def filter(self, record: logging.LogRecord) -> bool:
        if not getattr(record, "request_id", None):
            record.request_id = get_request_id()
        return True


# ===========================================================================
# 格式化器
# ===========================================================================
class JsonFormatter(logging.Formatter):
    """输出单行 JSON，便于 Railway / 云日志平台采集与检索。"""

    def format(self, record: logging.LogRecord) -> str:
        payload: Dict[str, Any] = {
            "ts": datetime.fromtimestamp(
                record.created, tz=timezone.utc
            ).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "module": record.module,
            "func": record.funcName,
            "line": record.lineno,
            "message": record.getMessage(),
            "request_id": getattr(record, "request_id", "-"),
        }
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        if record.stack_info:
            payload["stack"] = self.formatStack(record.stack_info)
        # 附加的自定义字段：logger.info("...", extra={"symbol": "MATH"})
        for key, value in record.__dict__.items():
            if key not in _RESERVED_LOG_RECORD_KEYS and not key.startswith("_"):
                payload[key] = value
        # ensure_ascii=False 保留中文；default=str 兜底非可序列化对象
        return json.dumps(payload, ensure_ascii=False, default=str)


# 控制台配色
_LEVEL_COLORS: Final[Dict[str, str]] = {
    "DEBUG": "\033[36m",     # 青
    "INFO": "\033[32m",      # 绿
    "WARNING": "\033[33m",   # 黄
    "ERROR": "\033[31m",     # 红
    "CRITICAL": "\033[35m",  # 紫
}
_COLOR_RESET: Final[str] = "\033[0m"


class ConsoleFormatter(logging.Formatter):
    """开发环境彩色可读输出：

    2026-10-07 21:03:11.482 | INFO     | app.main | [a1b2c3] 应用启动完成
    """

    def __init__(self, use_color: bool = True) -> None:
        super().__init__()
        self.use_color = use_color

    def format(self, record: logging.LogRecord) -> str:
        timestamp = (
            datetime.fromtimestamp(record.created, tz=timezone.utc)
            .astimezone()
            .strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
        )
        level = record.levelname
        if self.use_color:
            color = _LEVEL_COLORS.get(record.levelname, "")
            level = f"{color}{level:<8}{_COLOR_RESET}"
        else:
            level = f"{level:<8}"
        request_id = getattr(record, "request_id", "-")
        line = f"{timestamp} | {level} | {record.name} | [{request_id}] {record.getMessage()}"
        if record.exc_info:
            line += "\n" + self.formatException(record.exc_info)
        if record.stack_info:
            line += "\n" + self.formatStack(record.stack_info)
        return line


# ===========================================================================
# 初始化
# ===========================================================================
def _stdout_supports_color() -> bool:
    """判断 stdout 是否支持 ANSI 颜色（重定向到文件时不加色）。"""
    try:
        return bool(sys.stdout and sys.stdout.isatty())
    except (AttributeError, ValueError):
        return False


def setup_logging(
    level: Optional[str] = None,
    json_format: Optional[bool] = None,
    force: bool = False,
) -> None:
    """初始化全局日志配置。幂等：重复调用不会重复挂载 handler（除非 force=True）。

    :param level: 日志级别。未指定时取环境变量 LOG_LEVEL，
                  再退回 DEBUG（开发）/ INFO（生产）
    :param json_format: 是否输出 JSON。未指定时生产环境为 True，
                        或由环境变量 LOG_JSON=1/true/yes 强制开启
    :param force: 强制重新初始化（测试或重载场景）
    """
    settings = get_settings()

    root = logging.getLogger()
    if root.handlers and not force:
        return  # 已被初始化过，直接跳过

    resolved_level = (
        level or os.getenv("LOG_LEVEL") or ("DEBUG" if settings.DEBUG else "INFO")
    ).upper()

    if json_format is None:
        json_format = settings.is_production or os.getenv("LOG_JSON", "").lower() in {
            "1",
            "true",
            "yes",
        }

    handler = logging.StreamHandler(stream=sys.stdout)
    handler.setFormatter(
        JsonFormatter() if json_format else ConsoleFormatter(use_color=_stdout_supports_color())
    )
    handler.addFilter(RequestIdFilter())

    # 重置根 logger，保证第三方库（已自带 handler 的）也走统一格式
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(resolved_level)

    # --- uvicorn：交给根 logger 统一格式化，避免双份输出 ---
    for name in ("uvicorn", "uvicorn.error"):
        uvicorn_logger = logging.getLogger(name)
        uvicorn_logger.handlers.clear()
        uvicorn_logger.propagate = True
        uvicorn_logger.setLevel(resolved_level)

    access_logger = logging.getLogger("uvicorn.access")
    access_logger.handlers.clear()
    access_logger.propagate = True
    # 生产环境访问日志降噪：只记录 WARNING 以上
    access_logger.setLevel(logging.INFO if settings.DEBUG else logging.WARNING)

    # --- 三方库降噪 ---
    logging.getLogger("sqlalchemy.engine").setLevel(
        logging.INFO if settings.DB_ECHO else logging.WARNING
    )
    logging.getLogger("sqlalchemy.pool").setLevel(logging.WARNING)
    logging.getLogger("apscheduler").setLevel(logging.INFO)
    logging.getLogger("asyncio").setLevel(logging.WARNING)

    # 把 warnings 模块的告警也纳入日志
    logging.captureWarnings(True)

    logger.debug(
        "日志系统已初始化 level=%s json_format=%s app_env=%s",
        resolved_level,
        json_format,
        settings.APP_ENV,
    )


def get_logger(name: str) -> logging.Logger:
    """获取 logger 的标准入口，等价于 logging.getLogger(name)。"""
    return logging.getLogger(name)


# ===========================================================================
# 纯 ASGI 中间件：request_id 生成与透传
# ===========================================================================
class RequestIdMiddleware:
    """为每个 HTTP 请求生成/透传 request_id。

    行为：
      1. 优先复用请求头 X-Request-ID（便于前端/网关串联链路）
      2. 否则生成新的 uuid4 hex
      3. 绑定到 contextvar，供日志 filter 使用
      4. 在响应头回传 X-Request-ID
    用纯 ASGI 实现，避免 BaseHTTPMiddleware 在高并发/流式响应下的额外开销。
    """

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            # WebSocket / lifespan 直接放行（WS 在连接处自行绑定 request_id）
            await self.app(scope, receive, send)
            return

        header_key = REQUEST_ID_HEADER.lower().encode()
        incoming = None
        for key, value in scope.get("headers") or ():
            if key.lower() == header_key:
                incoming = value.decode("latin-1")
                break

        # 先算出最终 id，再用一次 set 绑定，避免重复绑定导致 token 无法还原
        request_id = incoming or new_request_id()

        async def send_wrapper(message: Dict[str, Any]) -> None:
            if message.get("type") == "http.response.start":
                headers = message.setdefault("headers", [])
                if not any(key.lower() == header_key for key, _ in headers):
                    headers.append((header_key, request_id.encode("latin-1")))
            await send(message)

        token = _request_id_ctx.set(request_id)
        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            reset_request_id(token)

# 文件路径: backend/app/core/alembic_support.py
# 用途: Alembic 相关的纯逻辑（数据库地址解析、日志脱敏），从 alembic/env.py 抽出来以便单测。
#
# 为什么要把这两个函数搬出 env.py
# ------------------------------------------------------------------
#   env.py 是 Alembic 的执行入口：它在模块顶层就访问 `alembic.context.config`，
#   并直接调用 run_migrations_online()。因此 **env.py 无法被当作普通模块导入**：
#     · 没有 Alembic 上下文时访问 context.config 会抛异常；
#     · 即使能导入，也会立刻尝试连库跑迁移。
#   这导致「地址解析优先级」「密码脱敏」这类逻辑完全无法单测 ——
#   而它们恰恰是最容易写错、又最不该出错的部分（配错地址 = 迁移打到错误的库）。
#
#   所以把纯逻辑放在这里，env.py 只做「读 ini + 调这里 + 交给 Alembic」。
#
# 不在 alembic/ 目录下加 __init__.py 的原因
# ------------------------------------------------------------------
#   若给 backend/alembic/ 加 __init__.py，它就会变成一个名为 alembic 的包，
#   在 backend/ 位于 sys.path 时会**遮蔽真正的 alembic 库**，
#   导致 `import alembic` / `alembic` 命令行全部失效。
#   所以 env.py 保持无包结构，纯逻辑放到 app/core 下。

from __future__ import annotations

import os
from typing import Mapping, Optional

__all__ = ["resolve_database_url", "masked_url", "ENV_VAR_ALEMBIC_URL"]

# 迁移专用环境变量名（优先级最高，本地用 SQLite 时只改它）
ENV_VAR_ALEMBIC_URL: str = "ALEMBIC_DATABASE_URL"


def resolve_database_url(
    ini_url: Optional[str] = None,
    *,
    env: Optional[Mapping[str, str]] = None,
    settings_url: Optional[str] = None,
) -> str:
    """按优先级解析迁移要使用的数据库地址。

    优先级（高 → 低）：
      ① 环境变量 ALEMBIC_DATABASE_URL
         迁移专用。本地不装 PostgreSQL 时设成
         `sqlite+aiosqlite:///./dev.db` 即可让 alembic 全部命令可用。
      ② 参数 ini_url（来自 alembic.ini 的 sqlalchemy.url）
         模板里默认留空，避免把连接串与密码提交进仓库。
      ③ settings_url，或 app.core.config.settings.DATABASE_URL
         与业务代码共用同一个真源，部署时无需额外配置。

    :param ini_url:      alembic.ini 里的 sqlalchemy.url（可为空字符串/None）
    :param env:          环境变量映射（默认 os.environ；测试可注入）
    :param settings_url: 显式指定兜底地址（默认从 settings 读取）
    :raises RuntimeError: 三者都为空时抛出（宁可起不来，也不要静默连到错误的库）
    """
    env_map = os.environ if env is None else env

    # ① 迁移专用变量
    url = (env_map.get(ENV_VAR_ALEMBIC_URL) or "").strip()

    # ② ini 里的配置
    if not url:
        url = (ini_url or "").strip()

    # ③ 与业务代码同一真源
    if not url:
        if settings_url is None:
            from app.core.config import get_settings

            settings_url = get_settings().DATABASE_URL
        url = (settings_url or "").strip()

    if not url:
        raise RuntimeError(
            f"无法确定数据库地址：请设置 {ENV_VAR_ALEMBIC_URL} 或 DATABASE_URL 环境变量，"
            "或在 alembic.ini 里填写 sqlalchemy.url"
        )
    return url


def masked_url(url: str) -> str:
    """把连接串里的密码替换成 ***，用于日志输出。

    `postgresql+asyncpg://jf:s3cret@host:5432/db` → `postgresql+asyncpg://jf:***@host:5432/db`

    没有密码（无冒号）或没有认证段（无 @）时原样返回。
    """
    if not url or "@" not in url:
        return url

    scheme, separator, rest = url.partition("://")
    if not separator:
        return url

    credentials, at, host = rest.partition("@")
    if not at:
        return url

    if ":" in credentials:
        user = credentials.split(":", 1)[0]
        credentials = f"{user}:***"

    return f"{scheme}://{credentials}@{host}"

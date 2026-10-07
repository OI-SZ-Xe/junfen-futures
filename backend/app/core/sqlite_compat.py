# 文件路径: backend/app/core/sqlite_compat.py
# 用途: 让「面向 PostgreSQL 的模型/迁移」能在 SQLite 上跑起来（本地开发零依赖）。
#
# 为什么需要这个模块
# ------------------------------------------------------------------
# 项目的正式数据库是 PostgreSQL，模型里用了两个 SQLite 不认的类型：
#   1) BigInteger 主键 —— SQLite 只有「INTEGER PRIMARY KEY」才是 rowid 别名，
#      BIGINT PRIMARY KEY 插入时不自动分配 id，会直接违反 NOT NULL。
#      （模型里 id 是 BigInteger，对应 PG 的 BIGSERIAL。）
#   2) postgresql.JSONB —— SQLite 没有这个类型。
#
# 于是本地开发（不装 PG）时，需要把这两个类型「就地降级」：
#   BigInteger → INTEGER、JSONB → JSON。
# 通过 SQLAlchemy 的 @compiles 钩子实现，**只对该方言生效**，不改模型代码。
#
# 为什么放在 app/core 而不是测试目录
# ------------------------------------------------------------------
#   因为它不只被测试用：alembic/env.py 在 SQLite 模式下也要用它
#   （否则本地无法 autogenerate / upgrade）。
#   之前 tests/conftest.py 与 tests/test_ws.py 各写了一份 BigInteger / JSONB 钩子，
#   属于重复；现在统一到这里，两处都改为调用本模块。
#
# 【对生产环境零影响】
#   @compiles 的第二个参数是方言名（"sqlite"），PostgreSQL 走的是原生渲染路径，
#   完全不受影响。因此本模块可以安全地在任何环境下被导入。

from __future__ import annotations

from typing import Optional

from sqlalchemy import BigInteger
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles

__all__ = [
    "is_sqlite_url",
    "register_sqlite_type_hooks",
    "render_type_for_dialect",
]

# 幂等标记：@compiles 是全局注册，重复注册同一个类型会被覆盖（无害但没必要）
_HOOKS_REGISTERED: bool = False


def is_sqlite_url(url: Optional[str]) -> bool:
    """判断连接串是否指向 SQLite。

    覆盖常见写法：
      · sqlite:///./dev.db
      · sqlite+aiosqlite:///:memory:
      · sqlite+aiosqlite:///C:/path/to/file.db
    """
    if not url:
        return False
    return str(url).strip().lower().startswith("sqlite")


def register_sqlite_type_hooks() -> None:
    """注册 SQLite 方言的类型降级钩子（幂等，可重复调用）。"""
    global _HOOKS_REGISTERED
    if _HOOKS_REGISTERED:
        return

    @compiles(BigInteger, "sqlite")
    def _bigint_to_integer(type_, compiler, **kw):  # noqa: ANN001, ARG001
        """SQLite 上的 BigInteger → INTEGER。

        这样主键才能享受 rowid 自动分配（与 PG 的 BIGSERIAL 行为等价）。
        """
        return "INTEGER"

    @compiles(JSONB, "sqlite")
    def _jsonb_to_json(type_, compiler, **kw):  # noqa: ANN001, ARG001
        """SQLite 上的 JSONB → JSON。

        SQLite 的 JSON 只是类型亲和性（affinity），实际按 TEXT 存；
        本地开发够用，正式环境仍是 PG 的原生 JSONB。
        """
        return "JSON"

    _HOOKS_REGISTERED = True


def render_type_for_dialect(type_: object, dialect_name: str) -> str:
    """把 SQLAlchemy 类型渲染成指定方言下的类型名（供测试对比用）。

    :param type_:        SQLAlchemy 类型实例（如 Numeric(18, 4)）
    :param dialect_name: "sqlite" / "postgresql" 等
    :return: 类型名（大写），无法渲染时返回类型名本身

    用途：测试里比较「两种建表路径」时，需要拿到类型名做归一化 ——
    SQLite 的反射结果（JSON）与模型的声明（JSONB）必然不同名，
    必须靠这个函数把两边都折算成「目标方言下的类型名」再比。
    """
    from sqlalchemy.dialects import postgresql, sqlite
    from sqlalchemy.schema import CreateTable

    dialects = {"sqlite": sqlite.dialect(), "postgresql": postgresql.dialect()}
    dialect = dialects.get(dialect_name)
    if dialect is None:
        return type(type_).__name__.upper()

    try:
        ddl = str(type_.compile(dialect=dialect))  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001
        return type(type_).__name__.upper()

    # 去掉长度/精度参数，只留类型名（便于跨路径比较）
    base = ddl.split("(", 1)[0].strip().upper()
    _ = CreateTable  # 保持导入清晰（部分方言渲染需要 schema 上下文）
    return base

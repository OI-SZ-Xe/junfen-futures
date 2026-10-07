# 文件路径: backend/app/api/__init__.py
# 用途: API 包出口 —— 暴露总路由与依赖别名，方便外部引用。
#
# 说明: 这里**不**在导入时构建路由表（避免副作用），只做符号转出。
#       实际的路由装配在 main.py 里完成。

from __future__ import annotations

from app.api.deps import (
    ClientIp,
    CurrentUser,
    DbSession,
    DirectorUser,
    OptionalUser,
    RedisDep,
    SuperDirectorUser,
    get_current_user,
    get_db,
    get_redis_dep,
    require_director,
    require_super_director,
)
from app.api.router import api_router

__all__ = [
    "api_router",
    "get_db",
    "get_redis_dep",
    "get_current_user",
    "require_director",
    "require_super_director",
    "DbSession",
    "RedisDep",
    "CurrentUser",
    "OptionalUser",
    "DirectorUser",
    "SuperDirectorUser",
    "ClientIp",
]

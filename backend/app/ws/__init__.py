# 文件路径: backend/app/ws/__init__.py
# 用途: WebSocket 包出口 —— 提供路由装配与常用符号，但不破坏导入顺序。
#
# 分层
# ------------------------------------------------------------------
#   manager.py   连接表、广播/单播、慢客户端隔离、断线冻结（不依赖 FastAPI 路由）
#   deps.py      鉴权、会话、频道权限校验（路由与 manager 都不必各自实现一遍）
#   game.py      /ws/game              Mode A 全局
#   channel.py   /ws/channel/{id}      频道玩家端
#   director.py  /ws/director/{id}     导演控制台
#
# ⚠️ 为什么这里**不在模块顶层**导入各端点（重要）
# ------------------------------------------------------------------
#   依赖方向是：tasks → services.broadcast → ws.manager
#   而端点模块（game/channel/director）反过来要用 services.broadcast.to_jsonable。
#   如果本文件在导入时就把三个端点模块拉进来，那么只要有人先 import ws.manager，
#   就会顺带执行本文件的顶层导入 → 触发 channel.py → 回头 import
#   services.broadcast（此时它才初始化到一半）→
#   ImportError: cannot import name 'to_jsonable' from partially initialized module
#   （这是真实踩到的错误，不是理论风险。）
#
#   解决办法：本文件顶层只定义函数与 __all__，端点一律**惰性导入**
#   （PEP 562 的模块级 __getattr__ + get_routers()）。
#   这样 import app.ws.manager 就只会执行 manager 本身，不会连带拉起端点。

from __future__ import annotations

from typing import TYPE_CHECKING, Any, List

if TYPE_CHECKING:  # 仅供类型检查器，运行时不执行（因此不会引入循环）
    from fastapi import APIRouter

    from app.ws.manager import ConnectionManager

__all__ = [
    "get_routers",
    "get_router_paths",
    "manager",
    "ConnectionManager",
    "reset_manager",
    "sweep_offline_presence",
    "OfflineSweepResult",
    "GLOBAL_CHANNEL_ID",
    "is_global_channel",
]


def get_routers() -> List["APIRouter"]:
    """返回三个 WebSocket 路由（惰性导入，见文件头说明）。

    在函数体内导入而不是模块顶层，是为了打断
    services.broadcast ↔ ws 端点的循环依赖。
    """
    from app.ws.channel import router as channel_router
    from app.ws.director import router as director_router
    from app.ws.game import router as game_router

    return [game_router, channel_router, director_router]


def get_router_paths(prefix: str = "/ws") -> List[str]:
    """三个端点的完整路径（供启动日志与文档核对，与设计文档 15.1 对齐）。"""
    from app.ws.channel import channel_path
    from app.ws.director import director_path
    from app.ws.game import game_path

    return [game_path(prefix), channel_path(prefix), director_path(prefix)]


# ---------------------------------------------------------------------------
# 惰性属性：from app.ws import manager 仍可用，但不会触发端点模块导入
# ---------------------------------------------------------------------------
def __getattr__(name: str) -> Any:
    """模块级惰性属性（PEP 562）。"""
    if name == "manager":
        from app.ws.manager import manager as _manager

        return _manager
    if name == "ConnectionManager":
        from app.ws.manager import ConnectionManager as _cls

        return _cls
    if name == "reset_manager":
        from app.ws.manager import reset_manager as _fn

        return _fn
    if name == "sweep_offline_presence":
        from app.ws.manager import sweep_offline_presence as _fn

        return _fn
    if name == "OfflineSweepResult":
        from app.ws.manager import OfflineSweepResult as _cls

        return _cls
    if name == "GLOBAL_CHANNEL_ID":
        from app.ws.deps import GLOBAL_CHANNEL_ID as _value

        return _value
    if name == "is_global_channel":
        from app.ws.deps import is_global_channel as _fn

        return _fn
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

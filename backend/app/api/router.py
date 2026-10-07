# 文件路径: backend/app/api/router.py
# 用途: API 总路由 —— 汇总各业务子路由，由 main.py 统一挂到 settings.API_PREFIX（/api）。
#
# 设计说明
# ------------------------------------------------------------------
# 【为什么在 router 里再包一层 /api 前缀之外的前缀】
#   各子路由自带领域前缀（/auth、/trade、/position ...），
#   这里只用 APIRouter() 汇总，不重复声明前缀；
#   全局前缀由 main.py 用 include_router(prefix=settings.API_PREFIX) 加上。
#   好处：改 API_PREFIX 只需改一处（例如未来要同时挂 /api 与 /v2）。
#
# 【已实现 / 未实现的模块】
#   已实现（本文件包含）：
#     auth          认证
#     trade         交易
#     position      持仓与结算
#     leaderboard   排行榜
#     loan          贷款（/status 可用，/borrow 与 /repay 返回 501，等待 services/loan.py）
#     achievement   成就（查询可用，解锁判定待 services/achievement.py）
#   未实现（脚手架文件仍为空，**故意不注册**）：
#     channel.py    频道（创建/加入/成员）
#     director.py   导演控制台（价格/事件/强平/公告）
#     admin.py      超级导演后台
#   不注册它们的原因：注册一个空模块会让 /docs 上出现一堆永远 404 的路径，
#   反而比「暂时看不到」更让人困惑。等模块落地时在这里补两行即可。

from __future__ import annotations

from fastapi import APIRouter

from app.api import achievement, auth, leaderboard, loan, position, trade

api_router = APIRouter()

# ---- 认证 ----
api_router.include_router(auth.router)

# ---- 交易与持仓 ----
api_router.include_router(trade.router)
api_router.include_router(position.router)

# ---- 贷款（部分骨架） ----
api_router.include_router(loan.router)

# ---- 排行与成就 ----
api_router.include_router(leaderboard.router)
api_router.include_router(achievement.router)

__all__ = ["api_router"]

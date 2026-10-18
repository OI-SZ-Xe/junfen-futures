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
#     symbols       品种表（公开，无认证）
#     market        行情 K 线（公开，无认证）
#     auth          认证
#     trade         交易
#     position      持仓与结算
#     leaderboard   排行榜
#     loan          贷款（借款 / 还款 / 状态）
#     achievement   成就（查询 + 解锁判定已由 services/achievement 挂钩）
#     channel       频道（创建 / 加入 / 详情 / 玩家列表 / 离开）
#     director      导演控制台（改价 / 事件 / 插针 / 强平 / 改资金 / 公告 / 状态 / 踢人）
#     admin         超级导演后台（导演申请审批 / 用户封禁 / 审计日志 / 频道总览）
#
# 【注册顺序为什么把 admin 放最后】
#   admin 的前缀是 /admin，与其它子路由（/auth、/trade ...）不冲突，
#   顺序本身不影响匹配。这里按「玩家侧 → 导演侧 → 超管侧」
#   的权限递进顺序排列，便于阅读与审查。

from __future__ import annotations

from fastapi import APIRouter

from app.api import (
    account,
    achievement,
    admin,
    auth,
    channel,
    director,
    dividend,
    leaderboard,
    loan,
    market,
    position,
    strategy,
    symbols,
    trade,
)

api_router = APIRouter()

# ---- 基础数据 ----
# 品种表：**公开、无认证、无数据库访问**（纯静态配置）。
# 放在最前注册：它是前端启动时最先需要的接口（比登录还早 —— 登录页就要显示品种名），
# 挂在 auth 之前也符合「公开数据 → 需登录 → 需权限」的阅读顺序。
api_router.include_router(symbols.router)

# ---- 行情（K 线）----
# 同样公开、不查数据库（Redis 只读）。
# 挂在 symbols 之后、auth 之前：两者都是「无需登录的行情基础数据」。
api_router.include_router(market.router)

# ---- 认证 ----
api_router.include_router(auth.router)

# ---- 账号（重置 / 重新开始）----
# 需要登录，走 CurrentUser 鉴权。
# 放在 auth 之后：它是「需要知道你是谁」的接口，语义上属于玩家自己的资料域。
api_router.include_router(account.router)

# ---- 交易与持仓 ----
api_router.include_router(trade.router)
api_router.include_router(position.router)

# ---- 贷款 ----
api_router.include_router(loan.router)

# ---- 排行与成就 ----
api_router.include_router(leaderboard.router)
api_router.include_router(achievement.router)
# 分红（规则 / 我的分红明细 / 下次倒计时）——
# 分红直接改余额、不进结算单，此前**没有任何途径**能让玩家看到自己的分红记录。
api_router.include_router(dividend.router)

# ---- 分红与成就（玩家自己的收益）----
# ★ AI 量化策略（2026-10-16）：需要登录（每个接口只能操作自己的策略）。
#   放在 dividend 之后、频道之前：它属于「玩家个人玩法」，与频道/导演无关。
api_router.include_router(strategy.router)

# ---- 频道与导演控制台（Mode B / C）----
# 注意 register 顺序：channel 在 director 之前。
# 两者路径前缀不同（/channel vs /director），本身不冲突；
# 这里保持「先玩家侧、后导演侧」的阅读顺序。
api_router.include_router(channel.router)
# ★ 频道榜：路径在 /channel 命名空间下（/api/channel/{id}/leaderboard），
#   但实现在 api/leaderboard.py（它属于“排行榜”职责）。
#   ⚠️ 必须在 channel.router **之后**注册：
#      channel.router 里先定义的 /{channel_id}/my_account 等具体子路径优先匹配，
#      而本 router 的子路径段数为 2（/{channel_id}/leaderboard），与它们互不冲突；
#      放后面是为了让“频道接口”在 OpenAPI 里维持成块，而不是被排行插在中间。
api_router.include_router(leaderboard.channel_router)
api_router.include_router(director.router)

# ---- 超级导演后台（最末一级权限，放在最后注册）----
# 注意：/admin/director/apply 是本模块里**唯一**的公开接口（申请人还没有账号），
# 其余接口全部要求 super_director（见 api/admin.py 文件头说明）。
api_router.include_router(admin.router)

__all__ = ["api_router"]

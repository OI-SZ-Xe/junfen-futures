# 文件路径: backend/app/schemas/__init__.py
# 用途: Pydantic 响应/请求模型的统一出口。
#
# 说明
# ------------------------------------------------------------------
# 只 re-export **部分已实现**的子模块。当前的事实（已逐行核对，别凭印象写）：
#   · 仍为空文件、尚未实现：event.py / news.py / tick.py —— 不导入（导入了也只能得到一个空包）
#   · 已实现但**未**在这里导出：channel.py / director.py / ws.py
#     （它们的消费方直接按模块路径导入，如 ws/*.py 里的
#      `from app.schemas.ws import WsMessageType`；是否收归本出口是可选的，
#      没必要为了「整齐」而改动已稳定的导入关系）
#
# ⚠️ 本注释曾经写着 channel.py / director.py / ws.py「尚未实现」——
#    那是过时信息。描述与实际不符的注释比没有注释更坑（会让人不敢用已能用的模块），
#    已按现状改正。

from __future__ import annotations

# ---- 公共基础 ----
from app.schemas.common import (
    MessageResponse,
    Money,
    Number,
    OptionalMoney,
    OrmModel,
    Page,
    PageMeta,
    Paginated,
    Ratio,
    page_meta,
)

# ---- 各业务域 ----
from app.schemas.achievement import (
    AchievementListResponse,
    AchievementOut,
    UnlockedAchievementOut,
)
from app.schemas.auth import (
    LoginRequest,
    LoginResponse,
    LogoutRequest,
    RefreshRequest,
    RegisterRequest,
    TokenPair,
)
from app.schemas.leaderboard import LeaderboardEntry, LeaderboardResponse
from app.schemas.loan import (
    LoanBorrowRequest,
    LoanOut,
    LoanRepayRequest,
    LoanRepayResponse,
    LoanStatusResponse,
)
from app.schemas.market import KlineBarOut, KlineListResponse
from app.schemas.order import OrderCancelResponse, OrderCreate, OrderOut
from app.schemas.position import PositionListResponse, PositionOut, PositionSummary
from app.schemas.settlement import SettlementListResponse, SettlementOut
from app.schemas.news import NewsListResponse, NewsOut
from app.schemas.account import AccountResetResponse, ResetUnlockedAchievement
from app.schemas.symbol import SymbolListResponse, SymbolOut
from app.schemas.trade import (
    CloseAllResponse,
    CloseRequest,
    CloseResultOut,
    LeverageTierOut,
    LiquidationOut,
    OrderResultOut,
    TradeOut,
    TradeRulesResponse,
)
from app.schemas.user import UserProfile, UserPublic, UserSummary

__all__ = [
    # 公共
    "OrmModel",
    "Money",
    "Number",
    "OptionalMoney",
    "Ratio",
    "MessageResponse",
    "PageMeta",
    "Paginated",
    "Page",
    "page_meta",
    # 用户与认证
    "UserPublic",
    "UserProfile",
    "UserSummary",
    "RegisterRequest",
    "LoginRequest",
    "LoginResponse",
    "RefreshRequest",
    "LogoutRequest",
    "TokenPair",
    # 交易
    "OrderCreate",
    "OrderOut",
    "OrderCancelResponse",
    "OrderResultOut",
    "TradeOut",
    "CloseRequest",
    "CloseResultOut",
    "CloseAllResponse",
    "LiquidationOut",
    # 交易规则（下单面板用）
    "LeverageTierOut",
    "TradeRulesResponse",
    # 持仓与结算
    "PositionOut",
    "PositionListResponse",
    "PositionSummary",
    "SettlementOut",
    "SettlementListResponse",
    # 贷款
    "LoanBorrowRequest",
    "LoanRepayRequest",
    "LoanOut",
    "LoanStatusResponse",
    "LoanRepayResponse",
    # 成就
    "AchievementOut",
    "UnlockedAchievementOut",
    "AchievementListResponse",
    # 排行榜
    "LeaderboardEntry",
    "LeaderboardResponse",
    # 品种
    "SymbolOut",
    "SymbolListResponse",
    # 行情（K 线）
    "KlineBarOut",
    "KlineListResponse",
    # 新闻
    "NewsOut",
    "NewsListResponse",
    # 账号重置
    "AccountResetResponse",
    "ResetUnlockedAchievement",
]

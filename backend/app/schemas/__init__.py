# 文件路径: backend/app/schemas/__init__.py
# 用途: Pydantic 响应/请求模型的统一出口。
#
# 说明
# ------------------------------------------------------------------
# 只 re-export **已实现**的子模块。脚手架里还有若干空文件
# （channel.py / director.py / event.py / news.py / tick.py / ws.py），
# 它们对应的功能尚未实现，因此这里**不**导入它们 ——
# 否则会得到一个「能导入但里面什么都没有」的假象，
# 更糟的是若从中 import 具体符号会直接 ImportError 把整个包拖垮。

from __future__ import annotations

# ---- 公共基础 ----
from app.schemas.common import (
    MessageResponse,
    Money,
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
from app.schemas.order import OrderCancelResponse, OrderCreate, OrderOut
from app.schemas.position import PositionListResponse, PositionOut, PositionSummary
from app.schemas.settlement import SettlementListResponse, SettlementOut
from app.schemas.trade import (
    CloseAllResponse,
    CloseRequest,
    CloseResultOut,
    LiquidationOut,
    OrderResultOut,
    TradeOut,
)
from app.schemas.user import UserProfile, UserPublic, UserSummary

__all__ = [
    # 公共
    "OrmModel",
    "Money",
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
]

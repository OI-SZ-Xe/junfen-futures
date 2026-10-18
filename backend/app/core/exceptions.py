# 文件路径: backend/app/core/exceptions.py
# 用途: 业务异常体系与全局异常处理器。
# 约定: 所有错误响应统一为 {"code": ..., "message": ..., "detail": ...}
#       前端按 code 做分支处理，不要依赖 message 文案（文案可能改动）。
# 用法: raise InsufficientMarginError(required=1200, available=800)

from __future__ import annotations

import logging
from typing import Any, Dict, Final, Optional

from fastapi import FastAPI, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy.exc import (
    DisconnectionError,
    IntegrityError,
    InterfaceError,
    OperationalError,
)
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.core.config import get_settings
from app.core.logging import REQUEST_ID_HEADER, get_request_id

logger = logging.getLogger(__name__)
settings = get_settings()


# ===========================================================================
# 错误码
# ===========================================================================
class ErrorCode:
    """错误码常量。"""

    # ---------- 通用 ----------
    INTERNAL_ERROR: Final[str] = "INTERNAL_ERROR"
    VALIDATION_ERROR: Final[str] = "VALIDATION_ERROR"
    HTTP_ERROR: Final[str] = "HTTP_ERROR"
    NOT_FOUND: Final[str] = "NOT_FOUND"
    CONFLICT: Final[str] = "CONFLICT"
    FORBIDDEN: Final[str] = "FORBIDDEN"
    RATE_LIMITED: Final[str] = "RATE_LIMITED"

    # ---------- 基础设施不可用 ----------
    # 与「业务错误」区分开：前端可以据此提示「稍后重试」而不是报错弹窗，
    # 监控也可以把它们单独归类（不应与真实代码缺陷混在一起告警）。
    DATABASE_UNAVAILABLE: Final[str] = "DATABASE_UNAVAILABLE"

    # ---------- 认证与用户 ----------
    AUTH_FAILED: Final[str] = "AUTH_FAILED"
    TOKEN_EXPIRED: Final[str] = "TOKEN_EXPIRED"
    TOKEN_INVALID: Final[str] = "TOKEN_INVALID"
    USER_NOT_FOUND: Final[str] = "USER_NOT_FOUND"
    USERNAME_TAKEN: Final[str] = "USERNAME_TAKEN"

    # ---------- 交易 ----------
    INSUFFICIENT_BALANCE: Final[str] = "INSUFFICIENT_BALANCE"
    INSUFFICIENT_MARGIN: Final[str] = "INSUFFICIENT_MARGIN"
    # 开仓后保证金率会**低于强平线**（即“一开仓就被强平”）。
    # ★ 为什么不复用 INSUFFICIENT_MARGIN：两者语义完全不同 ——
    #   · 保证金不足 = “钱不够，你根本下不了这一单”
    #   · 本码         = “钱够，但这一单开完你立刻会被强平”
    #   后者需要完全不同的提示（“减量或降杆杆”），混用会让玩家以为“再充点钱就行”。
    LIQUIDATION_IMMINENT: Final[str] = "LIQUIDATION_IMMINENT"
    # ★ 行情熔断：单品种波动过大 → **暂停该品种的新开仓**（2026-10-13）。
    #   ⚠️ 与 MARKET_CLOSED 的区别（不要合并，两者提示与处置完全不同）：
    #     · MARKET_CLOSED  = 行情未开启 / 频道已结束 → 整个市场都不可交易
    #     · SYMBOL_LOCKED  = **只有这一个品种**被临时锁 5 分钟，其余品种正常
    #   分开的另一个理由：SYMBOL_LOCKED 是**暂时的**（前端显示倒计时即可），
    #   而 MARKET_CLOSED 需要玩家去找导演 —— 混用会让玩家白等或白找。
    SYMBOL_LOCKED: Final[str] = "SYMBOL_LOCKED"
    LEVERAGE_EXCEEDED: Final[str] = "LEVERAGE_EXCEEDED"
    INVALID_QUANTITY: Final[str] = "INVALID_QUANTITY"
    INVALID_PRICE: Final[str] = "INVALID_PRICE"
    LIMIT_ORDER_EXPIRED: Final[str] = "LIMIT_ORDER_EXPIRED"
    SYMBOL_NOT_FOUND: Final[str] = "SYMBOL_NOT_FOUND"
    MARKET_CLOSED: Final[str] = "MARKET_CLOSED"

    # ---------- 持仓与订单 ----------
    POSITION_NOT_FOUND: Final[str] = "POSITION_NOT_FOUND"
    POSITION_LIQUIDATED: Final[str] = "POSITION_LIQUIDATED"
    ORDER_NOT_FOUND: Final[str] = "ORDER_NOT_FOUND"

    # ---------- 账号重置 ----------
    # 不满足重置条件（未资不抵债）时返回。与「权限不足」区分：
    # 这不是「你没资格」，而是「现在还不能」——前端提示文案完全不同。
    RESET_NOT_ALLOWED: Final[str] = "RESET_NOT_ALLOWED"

    # ---------- 贷款 ----------
    LOAN_NOT_FOUND: Final[str] = "LOAN_NOT_FOUND"
    LOAN_LIMIT_EXCEEDED: Final[str] = "LOAN_LIMIT_EXCEEDED"
    LOAN_REPAY_EXCEEDED: Final[str] = "LOAN_REPAY_EXCEEDED"
    LOAN_OVERDUE: Final[str] = "LOAN_OVERDUE"
    # 已有未结清的贷款：业务规则「必须先还完上一笔才能再借」
    LOAN_ALREADY_ACTIVE: Final[str] = "LOAN_ALREADY_ACTIVE"
    # 频道内不支持贷款（用户拍板 D1）。
    # ★ 为什么不复用 LOAN_NOT_FOUND / FORBIDDEN：
    #   · 前者是「你没有贷款」，与「这里不能借」是两件事；
    #   · 后者是权限问题，而这是**功能范围**问题（整个频道玩法就不含贷款）——
    #     API 层据此返回 400（不是 403），前端据此显示「频道内不支持贷款」而不是“你没权限”。
    LOAN_NOT_AVAILABLE_IN_CHANNEL: Final[str] = "LOAN_NOT_AVAILABLE_IN_CHANNEL"

    # ---------- 频道 ----------
    CHANNEL_NOT_FOUND: Final[str] = "CHANNEL_NOT_FOUND"
    CHANNEL_JOIN_FAILED: Final[str] = "CHANNEL_JOIN_FAILED"
    CHANNEL_KICKED: Final[str] = "CHANNEL_KICKED"
    # 频道钱包不存在（数据不一致：玩家在频道里但没有 channel_accounts 行）。
    # ★ 为什么单独一个码：它不是「频道不存在」（CHANNEL_NOT_FOUND），
    #   而是「频道在、你也加入了，但你的钱包行丢了」——排查方向完全不同：
    #   前者是邀请码问题，后者是**数据完整性问题**（迁移/清库/手工删表）。
    CHANNEL_ACCOUNT_NOT_FOUND: Final[str] = "CHANNEL_ACCOUNT_NOT_FOUND"

    # ---------- 超级导演后台 ----------
    # ---------- 超管后台 ----------
    DIRECTOR_APPLICATION_NOT_FOUND: Final[str] = "DIRECTOR_APPLICATION_NOT_FOUND"
    DIRECTOR_APPLICATION_NOT_PENDING: Final[str] = "DIRECTOR_APPLICATION_NOT_PENDING"
    # 运营封禁（与断线冻结区分：前端需要分别提示）
    USER_BANNED: Final[str] = "USER_BANNED"
    SELF_OPERATION_FORBIDDEN: Final[str] = "SELF_OPERATION_FORBIDDEN"

    # ---------- 超管后台：用户销毁类操作（P25）----------
    # 超级导演账号受保护（不可删除）。
    # ★ 为什么不复用 SELF_OPERATION_FORBIDDEN：
    #   那个是「不能对自己」，这个是不管对谁都不能动**超管账号** ——
    #   两者在“封自己”与“删除另一个超管”上刚好重合，但语义与对策不同：
    #   前者提示“你不能删你自己”，后者提示“超管账号不可删（找超管自己决定）”。
    SUPER_DIRECTOR_PROTECTED: Final[str] = "SUPER_DIRECTOR_PROTECTED"
    # 目标用户还有未平仓持仓（删除是**硬删**，必须先让人知道仓会一起没）。
    # ★ 单独一个码而不是用 CONFLICT：
    #   前端要据此渲染「带上 ?force=true 再确认」的分支，
    #   CONFLICT 太宽了（它还被审批类冲突用着）。
    USER_HAS_ACTIVE_POSITIONS: Final[str] = "USER_HAS_ACTIVE_POSITIONS"
    # 二次确认的用户名与目标不一致（删除接口）。
    # ★ 与 INVALID_PASSWORD 分开：那个是**密码**错，这个是**用户名**打错，
    #   前端要聚焦的输入框不同。
    USER_CONFIRMATION_MISMATCH: Final[str] = "USER_CONFIRMATION_MISMATCH"
    # 批量删除命中数超过单次上限（settings.BULK_DELETE_MAX，默认 200）。
    # ★ 单独一个码而不是 VALIDATION_ERROR：
    #   前端要据此显示“请缩小前缀范围”并**保留预览结果**（让用户看到到底命中了多少），
    #   VALIDATION_ERROR 太笼统，会被当成“参数格式错”去重填表单。
    #   审计上也要能区分：“有人真的删了” vs “有人试图删但被上限拦住”。
    BULK_DELETE_LIMIT_EXCEEDED: Final[str] = "BULK_DELETE_LIMIT_EXCEEDED"

    # ---------- 账号安全 ----------
    # 「修改密码时旧密码错误」单独一个码（不复用 AUTH_FAILED）的原因：
    #   AUTH_FAILED 是「登录失败」（此时没有登录态，前端应跳登录页）；
    #   而这个错误发生在**已登录**状态下的一次确认，前端应当聚焦在
    #   「旧密码」输入框上原地报错，而不是把人踢到登录页。
    INVALID_PASSWORD: Final[str] = "INVALID_PASSWORD"

    # ---------- AI 量化策略（2026-10-16）----------
    # 策略不存在（含「存在但不是你的」—— 后者一律返回 404，
    # 不暴露“这个 ID 真的存在”这个信息，与项目其它资源的处理一致）。
    STRATEGY_NOT_FOUND: Final[str] = "STRATEGY_NOT_FOUND"
    # 已解锁过（重复解锁）
    STRATEGY_ALREADY_UNLOCKED: Final[str] = "STRATEGY_ALREADY_UNLOCKED"
    # 未解锁就创建 / 启动（前端应引导去解锁页）
    STRATEGY_NOT_UNLOCKED: Final[str] = "STRATEGY_NOT_UNLOCKED"
    # 参数越界 / 缺字段
    PARAMS_INVALID: Final[str] = "PARAMS_INVALID"
    # 已有活跃策略（每人同时最多 1 个）
    ACTIVE_STRATEGY_EXISTS: Final[str] = "ACTIVE_STRATEGY_EXISTS"
    # 策略池余额不足（★ 与 INSUFFICIENT_BALANCE 严格区分：那个是主账户的钱）
    STRATEGY_POOL_INSUFFICIENT: Final[str] = "STRATEGY_POOL_INSUFFICIENT"
    # 当前状态不允许启动（如 stopped / liquidated 已是终态）
    STRATEGY_CANNOT_START: Final[str] = "STRATEGY_CANNOT_START"
    # 池子太小（启动前要求 ≥ 单次算力 × 2，否则启动后一分钟就停）
    POOL_TOO_SMALL: Final[str] = "POOL_TOO_SMALL"
    # 还有持仓时不允许出金 / 停止（否则 AI 会把仓留在没人管的池子里）
    STRATEGY_HAS_POSITION: Final[str] = "STRATEGY_HAS_POSITION"


# ===========================================================================
# 业务异常基类
# ===========================================================================
class AppException(Exception):
    """所有可预期业务异常的基类。

    子类只需覆盖 code / message / status_code 三个类属性即可。

    :cvar expected: 是否为「预期内的降级」而非故障。
        默认 False。当依赖不可用（如 DatabaseUnavailableError，503）时置 True，
        这样日志会以 WARNING 记录、**不打堆栈** —— 否则一个预期内的降级
        会在每次请求时打印一整套 Traceback，把真正的错误淹没，
        也会误导监控（把「依赖挂了」当成「代码有 bug」）。
    """

    code: str = ErrorCode.INTERNAL_ERROR
    message: str = "服务器内部错误"
    status_code: int = status.HTTP_400_BAD_REQUEST
    expected: bool = False

    def __init__(
        self,
        message: Optional[str] = None,
        *,
        detail: Any = None,
        code: Optional[str] = None,
        status_code: Optional[int] = None,
    ) -> None:
        # 优先使用实例级覆盖值，其次使用类属性，便于同一异常携带不同文案
        self.code = code or type(self).code
        self.message = message or type(self).message
        self.detail = detail
        if status_code is not None:
            self.status_code = status_code
        super().__init__(self.message)

    def to_dict(self) -> Dict[str, Any]:
        """转换为统一错误响应体。"""
        return {"code": self.code, "message": self.message, "detail": self.detail}

    def __repr__(self) -> str:  # pragma: no cover - 调试辅助
        return f"<{type(self).__name__} code={self.code} status={self.status_code}>"


# ===========================================================================
# 通用异常
# ===========================================================================
class ResourceNotFoundError(AppException):
    """请求的资源不存在。"""

    code: str = ErrorCode.NOT_FOUND
    message: str = "资源不存在"
    status_code: int = status.HTTP_404_NOT_FOUND


class ConflictError(AppException):
    """资源状态冲突（如重复注册、并发写入）。"""

    code: str = ErrorCode.CONFLICT
    message: str = "资源冲突"
    status_code: int = status.HTTP_409_CONFLICT


class RateLimitedError(AppException):
    """请求过于频繁。"""

    code: str = ErrorCode.RATE_LIMITED
    message: str = "请求过于频繁，请稍后再试"
    status_code: int = status.HTTP_429_TOO_MANY_REQUESTS


class DatabaseUnavailableError(AppException):
    """数据库暂时不可用（已熔断 / 连接失败 / 连接超时）。

    为什么用 503 而不是 500：
      · 500 会被当成「代码缺陷」，污染错误告警；
      · 503 语义准确（服务暂时不可用），前端可提示「稍后重试」，
        平台与网关也能识别出这是后端依赖问题而非程序 bug。
    为什么必须**快速**抛出（见 api/deps.get_db）：
      DB 不可达时 asyncpg 默认要等 21s（实测），加上连接超时后也要 ~2s；
      若不快速失败，每个 API 请求都会挂 2s 再报 500，
      在并发下很快耗尽连接池与 worker，把小故障放大成站点不可用。
    """

    code: str = ErrorCode.DATABASE_UNAVAILABLE
    message: str = "数据库暂时不可用，请稍后重试"
    status_code: int = status.HTTP_503_SERVICE_UNAVAILABLE
    # 预期内的降级：日志只记 WARNING、不打堆栈（见 AppException.expected 说明）
    expected: bool = True


# ===========================================================================
# 认证与权限异常
# ===========================================================================
class AuthenticationError(AppException):
    """用户名或密码错误。"""

    code: str = ErrorCode.AUTH_FAILED
    message: str = "用户名或密码错误"
    status_code: int = status.HTTP_401_UNAUTHORIZED


class TokenExpiredError(AppException):
    """访问令牌已过期。"""

    code: str = ErrorCode.TOKEN_EXPIRED
    message: str = "登录已过期，请重新登录"
    status_code: int = status.HTTP_401_UNAUTHORIZED


class InvalidTokenError(AppException):
    """令牌非法（签名错误、类型不符、缺少声明）。"""

    code: str = ErrorCode.TOKEN_INVALID
    message: str = "登录凭证无效，请重新登录"
    status_code: int = status.HTTP_401_UNAUTHORIZED


class PermissionDeniedError(AppException):
    """已登录但权限不足（如非导演访问导演接口）。"""

    code: str = ErrorCode.FORBIDDEN
    message: str = "没有执行该操作的权限"
    status_code: int = status.HTTP_403_FORBIDDEN


class InvalidPasswordError(AppException):
    """旧密码校验失败（修改密码时）。

    为什么是 403 而不是 401：
      调用方**已经通过令牌认证**（用户是登录状态），这次失败的是
      「对敏感操作的二次确认」。用 401 会让前端误以为令牌过期，
      触发刷新流程甚至把人踢下线 —— 而他只是把旧密码打错了。
      这与导演控制台敏感操作的密码校验保持同一策略（见 api/director.py）。
    """

    code: str = ErrorCode.INVALID_PASSWORD
    message: str = "旧密码不正确"
    status_code: int = status.HTTP_403_FORBIDDEN


class UserNotFoundError(ResourceNotFoundError):
    """用户不存在。"""

    code: str = ErrorCode.USER_NOT_FOUND
    message: str = "用户不存在"


class UsernameAlreadyExistsError(ConflictError):
    """用户名已被占用。"""

    code: str = ErrorCode.USERNAME_TAKEN
    message: str = "用户名已被占用"


# ===========================================================================
# 交易异常
# ===========================================================================
class InsufficientBalanceError(AppException):
    """可用资金不足，无法下单或还款。"""

    code: str = ErrorCode.INSUFFICIENT_BALANCE
    message: str = "可用资金不足"
    status_code: int = status.HTTP_400_BAD_REQUEST

    def __init__(
        self,
        message: Optional[str] = None,
        *,
        required: Optional[float] = None,
        available: Optional[float] = None,
    ) -> None:
        super().__init__(message, detail={"required": required, "available": available})


class InsufficientMarginError(AppException):
    """保证金不足，无法开仓。"""

    code: str = ErrorCode.INSUFFICIENT_MARGIN
    message: str = "保证金不足，无法开仓"
    status_code: int = status.HTTP_400_BAD_REQUEST

    def __init__(
        self,
        message: Optional[str] = None,
        *,
        required: Optional[float] = None,
        available: Optional[float] = None,
    ) -> None:
        super().__init__(message, detail={"required": required, "available": available})


class LiquidationImminentError(AppException):
    """开仓后保证金率会低于强平线（一开仓就会被强平）。

    ★ 为什么需要这条校验（它防的是一笔**必然的亏损**）：
      高价杆 + 手填接近满仓时，**开仓手续费本身**就能把钱花到门槛以下：
        fee = 名义 × 0.01% = 保证金 × 杆杆 × 0.01%
      而维持保证金门槛只有保证金的 0.5%~1.0% —— 100 倍时 fee 已达保证金的 1%，
      **单是手续费就超过了门槛**。
      不拦的话：下单成功（201）→ 余额扣对 → 持仓建对 →
      **500ms 后的下一个 tick 就被强平**，玩家白交两次手续费（开+平）。
      全程不报错，玩家只会觉得“这游戏莫名其妙吃我钱”——
      而现实期货里这种单也不该被接受。

    ★ 门槛按**该笔的杠杆**分档（1~10 倍 0.10% / 11~100 倍 0.25% /
      101~1000 倍 0.50%），与真正强平时用的是同一个值。
      门槛越低 = 触发越晚 = 越宽松（判定是 ratio ≤ 门槛）。

    ⚠️ 与 InsufficientMarginError 的区别见 ErrorCode 处的注释。
    """

    code: str = ErrorCode.LIQUIDATION_IMMINENT
    message: str = "开仓后保证金率将低于强平线，该单会被立即强平"
    status_code: int = status.HTTP_400_BAD_REQUEST

    def __init__(
        self,
        message: Optional[str] = None,
        *,
        margin_ratio_after: Optional[float] = None,
        maintenance_margin: Optional[float] = None,
        max_quantity: Optional[float] = None,
        used_ratio: Optional[float] = None,
        leverage: Optional[int] = None,
        channel_id: Optional[int] = None,
    ) -> None:
        """
        :param margin_ratio_after: 开仓后的预估保证金率（**风控口径**，保留向后兼容）
        :param maintenance_margin: 该笔杠杆对应的维持保证金门槛
        :param max_quantity:       建议的安全手数（可能为 None）
        :param used_ratio:         本单占用“下单前可用资金”的比例（= 金额+手续费 ÷ 可用资金）
                                   —— 新文案的主线数字；旧前端不认识它也不会出问题
        :param leverage:           归一化后的有效杠杆（0 → 1），供前端展示与诊断
        :param channel_id:         ★★ 钱包域（None = Mode A；数字 = 该频道）。

        ★★ `channel_id` 为什么必需（这是一个真实缺陷的修复）：
           `services/trade.py` 在预检拦下订单时会传 `channel_id=`，
           而本类此前**没有这个参数** —— 于是每次“拦住一笔危险的限价单/市价单”
           都会在构造异常时抛 `TypeError: __init__() got an unexpected keyword
           argument 'channel_id'`。
           后果非常隐蔽：
             · 本该返回 **400 + LIQUIDATION_IMMINENT**（前端据此显示“风险极高”文案）
             · 实际返回 **500 内部错误**（前端只能显示“服务器错误”）
           而**只有真正触发预检的那一类订单**才会走到这里 ——
           恰恰是“最需要给玩家一个明确解释”的那一种。
           （本项由 `tests/test_trade.py::TestLiquidationImminentGuard` 与
             `tests/test_maintenance_margin_tiers.py` 发现。）
        """
        super().__init__(
            message,
            detail={
                "margin_ratio_after": margin_ratio_after,
                "maintenance_margin": maintenance_margin,
                "max_quantity": max_quantity,
                "used_ratio": used_ratio,
                "leverage": leverage,
                # 多个频道并行时，排查能看出是哪一次请求被拦（与强平日志同一口径）
                "channel_id": channel_id,
            },
        )


class LeverageExceededError(AppException):
    """杠杆倍数超出允许范围（0–1000 倍，且受纯资金分级限制）。"""

    code: str = ErrorCode.LEVERAGE_EXCEEDED
    message: str = "杠杆倍数超出允许范围"
    status_code: int = status.HTTP_400_BAD_REQUEST

    def __init__(
        self,
        message: Optional[str] = None,
        *,
        leverage: Optional[float] = None,
        allowed_max: Optional[float] = None,
    ) -> None:
        super().__init__(
            message, detail={"leverage": leverage, "allowed_max": allowed_max}
        )


class InvalidQuantityError(AppException):
    """下单数量不合法：最小 1 手，大于 1 手允许小数。"""

    code: str = ErrorCode.INVALID_QUANTITY
    message: str = "下单数量不合法：最小 1 手，超过 1 手可带小数"
    status_code: int = status.HTTP_400_BAD_REQUEST


class InvalidPriceError(AppException):
    """限价单价格不合法。"""

    code: str = ErrorCode.INVALID_PRICE
    message: str = "委托价格不合法"
    status_code: int = status.HTTP_400_BAD_REQUEST


class LimitOrderExpiredError(AppException):
    """限价单已过期（有效期 3 分钟）。"""

    code: str = ErrorCode.LIMIT_ORDER_EXPIRED
    message: str = "限价单已过期（有效期 3 分钟）"
    status_code: int = status.HTTP_400_BAD_REQUEST


class SymbolNotFoundError(ResourceNotFoundError):
    """交易品种不存在。"""

    code: str = ErrorCode.SYMBOL_NOT_FOUND
    message: str = "交易品种不存在"


class MarketClosedError(AppException):
    """行情未开启或频道已结束，不接受下单。"""

    code: str = ErrorCode.MARKET_CLOSED
    message: str = "行情未开启或已结束，暂不可交易"
    status_code: int = status.HTTP_403_FORBIDDEN


class SymbolLockedError(AppException):
    """该品种处于**行情熔断**中，暂停新开仓（平仓不受影响）。

    ★ 为什么单独一个异常而不是复用 MarketClosedError：
      · 语义：整个市场关了 vs **单一品种**波动过大被临时锁；
      · 前端处置：前者无倒计时、要去找导演；后者有倒计时、等着就行。
    ★ 为什么是 400 而不是 403：
      403 在本项目里表示「你（这个账号）没有权限」——而熔断与**谁**在交易无关，
      它是**行情状态**决定的，换个人来一样下不了单。用 403 会引导前端提示
      「权限不足」，完全指向错误的排查方向。
    """

    code: str = ErrorCode.SYMBOL_LOCKED
    message: str = "该品种因波动过大已暂停交易"
    status_code: int = status.HTTP_400_BAD_REQUEST


# ===========================================================================
# 持仓 / 订单异常
# ===========================================================================
class PositionNotFoundError(ResourceNotFoundError):
    """持仓不存在或已平仓。"""

    code: str = ErrorCode.POSITION_NOT_FOUND
    message: str = "持仓不存在或已平仓"


class OrderNotFoundError(ResourceNotFoundError):
    """订单不存在。"""

    code: str = ErrorCode.ORDER_NOT_FOUND
    message: str = "订单不存在"


class PositionLiquidatedError(AppException):
    """该持仓已因保证金率 ≤ 0.5% 被强制平仓。"""

    code: str = ErrorCode.POSITION_LIQUIDATED
    message: str = "该持仓已爆仓平仓"
    status_code: int = status.HTTP_400_BAD_REQUEST


# ===========================================================================
# 贷款异常
# ===========================================================================
class LoanNotFoundError(ResourceNotFoundError):
    """当前没有未结清的贷款。"""

    code: str = ErrorCode.LOAN_NOT_FOUND
    message: str = "当前没有未结清的贷款"


class LoanLimitExceededError(AppException):
    """借款金额超出上限（最高 200000）。"""
    code: str = ErrorCode.LOAN_LIMIT_EXCEEDED
    message: str = "借款金额超出上限"
    status_code: int = status.HTTP_400_BAD_REQUEST

    def __init__(
        self,
        message: Optional[str] = None,
        *,
        amount: Optional[float] = None,
        limit: Optional[float] = None,
    ) -> None:
        super().__init__(message, detail={"amount": amount, "limit": limit})


class LoanAlreadyActiveError(ConflictError):
    """已有未结清的贷款，必须先还完上一笔才能再借。

    用 409（Conflict）而不是 400：这不是参数格式错误，而是**当前资源状态**不允许
    （已经存在一笔 active 贷款）。前端可按 code 分支，直接引导玩家去还款。
    """

    code: str = ErrorCode.LOAN_ALREADY_ACTIVE
    message: str = "已有未结清的贷款，请先还清后再借"


class LoanRepayExceededError(AppException):
    """还款金额超出应还金额。"""

    code: str = ErrorCode.LOAN_REPAY_EXCEEDED
    message: str = "还款金额超出应还金额"
    status_code: int = status.HTTP_400_BAD_REQUEST


class LoanOverdueError(AppException):
    """借款超过 100000 且已逾期：必须在 1 小时内还清，否则强制平仓。"""

    code: str = ErrorCode.LOAN_OVERDUE
    message: str = "借款超过 100000，必须在 1 小时内还清"
    status_code: int = status.HTTP_400_BAD_REQUEST


class LoanNotAvailableInChannelError(AppException):
    """频道内不支持贷款（用户拍板规则 D1）。

    ★ 为什么是 400 而不是 403：
      403 的含义是「你没资格」，会让前端显示“权限不足，请联系管理员”之类的文案；
      而真实原因是**这个玩法里就没有贷款这个功能**（频道是隔离的沙盒，
      没有贷款也就没有逾期强平那套叙事）。因此 400 + 专用错误码，
      前端据此显示「频道内不支持贷款」并隐藏借款入口。

    ⚠️ 这条规则同时意味着：频道域下“总欠款”恒为 0（不扣贷款本息），
       因此频道的纯资金 = 频道余额 − 浮盈 —— 由 services.trade.get_pure_capital 实现。
    """

    code: str = ErrorCode.LOAN_NOT_AVAILABLE_IN_CHANNEL
    message: str = "频道内不支持贷款"
    status_code: int = status.HTTP_400_BAD_REQUEST

    def __init__(self, message: str = "频道内不支持贷款", *, channel_id: Optional[int] = None) -> None:
        # detail 带上 channel_id：多个频道并行时，日志里能看出是哪一次请求被拒
        super().__init__(message, detail={"channel_id": channel_id})


# ===========================================================================
# 频道异常
# ===========================================================================
class ChannelNotFoundError(ResourceNotFoundError):
    """频道不存在。"""

    code: str = ErrorCode.CHANNEL_NOT_FOUND
    message: str = "频道不存在"


class ChannelJoinFailedError(AppException):
    """加入频道失败（邀请码错误、频道已结束等）。"""

    code: str = ErrorCode.CHANNEL_JOIN_FAILED
    message: str = "加入频道失败，请检查邀请码"
    status_code: int = status.HTTP_400_BAD_REQUEST


class ChannelKickedError(AppException):
    """已被导演移出频道。"""

    code: str = ErrorCode.CHANNEL_KICKED
    message: str = "你已被移出该频道"
    status_code: int = status.HTTP_403_FORBIDDEN


# ===========================================================================
# 超级导演后台异常（P24：导演注册与审批 / 用户封禁）
# ===========================================================================
class DirectorApplicationNotFoundError(ResourceNotFoundError):
    """导演申请不存在。"""

    code: str = ErrorCode.DIRECTOR_APPLICATION_NOT_FOUND
    message: str = "导演申请不存在"


class DirectorApplicationNotPendingError(ConflictError):
    """该申请已被审批过（避免重复批准 / 先拒后批）。

    用 409 而不是 400：不是参数格式错，而是**当前资源状态**不允许
    （这条申请已经不在 pending 了）。前端可按 code 分支，
    直接刷新列表而不是弹「参数错误」。

    这一层不能省：批准会把申请里的用户名与密码**真正建成一个导演账号**。
    若允许对同一条申请反复批准，就会重复建号（或因用户名冲突半途报错）。
    """

    code: str = ErrorCode.DIRECTOR_APPLICATION_NOT_PENDING
    message: str = "该申请已被审批，无法重复处理"


class UserBannedError(AppException):
    """账号已被超级导演封禁（运营封禁，非断线冻结）。

    与断线冻结分开用一个错误码，原因：
      · 断线冻结是「你断线太久了」，重连即恢复，属于**临时**状态；
      · 运营封禁是「你被管理员封了」，需要人工解封，属于**持续**状态。
    两者给玩家的提示文案与后续动作完全不同，用同一个 FORBIDDEN
    会让前端只能写「账户异常，请联系管理员」这种含糊提示。
    """

    code: str = ErrorCode.USER_BANNED
    message: str = "账号已被封禁，暂时无法交易"
    status_code: int = status.HTTP_403_FORBIDDEN


class SelfOperationForbiddenError(AppException):
    """不能对自己执行该管理操作（如超级导演封禁自己）。

    为什么需要：超级导演全系统唯一。若允许其封禁自己，
    就没有任何人能解封 —— 整套后台管理永久锁死，只能改数据库。
    """

    code: str = ErrorCode.SELF_OPERATION_FORBIDDEN
    message: str = "不能对自己执行该操作"
    status_code: int = status.HTTP_400_BAD_REQUEST


class SuperDirectorProtectedError(AppException):
    """超级导演账号受保护，不可被删除（P25）。

    两个触发点共用同一个码：
      ① 删除单个用户时，目标是 super_director；
      ② 批量清理时，前缀**匹配到了** super_director（直接拒绝整批）。

    ★ 为什么批量那条要“拒绝整批”而不是“跳过超管继续删”：
      静默跳过会让操作者以为“这批全清干净了”，而实际上留下了账号；
      更坏的情况是他事后发现榜上还有个熟悉的 ID，却不知道那是不是自己漏的。
      直接拒绝会强制他改一个**更精确的前缀**（这本来就是他的本意）。
    """

    code: str = ErrorCode.SUPER_DIRECTOR_PROTECTED
    message: str = "超级导演账号受保护，不可删除"
    status_code: int = status.HTTP_403_FORBIDDEN


class UserHasActivePositionsError(ConflictError):
    """目标用户还有未平仓持仓，删除前需要显式确认（P25）。

    用 409 而不是 400：不是参数写错，而是**资源当前状态**不允许直接执行
    （与 DirectorApplicationNotPendingError 同一类）。前端据此弹
    「他还有 N 个持仓，确认要连仓一起删吗？」并带上 force=true 重试。
    """

    code: str = ErrorCode.USER_HAS_ACTIVE_POSITIONS
    message: str = "该用户还有未平仓持仓，需要显式确认后才会删除"
    status_code: int = status.HTTP_409_CONFLICT


class UserConfirmationMismatchError(AppException):
    """二次确认的用户名与实际不符（P25）。"""

    code: str = ErrorCode.USER_CONFIRMATION_MISMATCH
    message: str = "二次确认的用户名不匹配"
    status_code: int = status.HTTP_400_BAD_REQUEST


class BulkDeleteLimitExceededError(AppException):
    """批量删除的命中数超过单次上限（P25 补：settings.BULK_DELETE_MAX）。

    用 400 而不是 403：这不是“你没资格”，而是“请把范围改小一点” ——
    用户改一个前缀就能继续，所以提示必须给出**下一步动作**。
    """

    code: str = ErrorCode.BULK_DELETE_LIMIT_EXCEEDED
    message: str = "单次批量删除数量超过上限，请缩小前缀范围"
    status_code: int = status.HTTP_400_BAD_REQUEST


# ===========================================================================
# AI 量化策略异常（2026-10-16）
# ===========================================================================
class StrategyNotFoundError(ResourceNotFoundError):
    """策略不存在（或不属于当前用户）。

    ★ 为什么“不是你的”也报 404 而不是 403：
      403 等于告诉攻击者「这个 ID 真的存在，只是你没权限」——
      可以据此枚举出全局一共有多少条策略、哪些 ID 被占了。
      项目对其它资源也是同一策略（不暴露存在性）。
    """

    code: str = ErrorCode.STRATEGY_NOT_FOUND
    message: str = "策略不存在"


class StrategyAlreadyUnlockedError(ConflictError):
    """该策略已经解锁过（不需要再付一次钱）。

    ★ 为什么是 409 而不是 400：不是参数格式错，而是**资源当前状态**已满足。
      前端据此直接把按钮切成“已解锁”，而不是弹一个红色错误。
    """

    code: str = ErrorCode.STRATEGY_ALREADY_UNLOCKED
    message: str = "该策略已解锁，无需重复购买"


class StrategyNotUnlockedError(AppException):
    """还没解锁该策略。

    用 403：这确实是「你没资格用这个策略」，而且前端应该引导去解锁。
    与 STRATEGY_NOT_FOUND（404，不暴露存在性）语义不同：
    策略**本身是公开可见的**（市场页所有人都能看），只是不能用。
    """

    code: str = ErrorCode.STRATEGY_NOT_UNLOCKED
    message: str = "尚未解锁该策略"
    status_code: int = status.HTTP_403_FORBIDDEN


class StrategyParamsInvalidError(AppException):
    """策略参数不合法（越界 / 缺字段 / 跨参数矛盾）。

    ★ detail 里带上**哪一个参数错了 + 合法范围**：
      创建页是一个表单，玩家需要知道该改哪一项。只说“参数不合法”
      会让他把五个滑条全部重调一遍。
    """

    code: str = ErrorCode.PARAMS_INVALID
    message: str = "策略参数不合法"
    status_code: int = status.HTTP_400_BAD_REQUEST

    def __init__(self, message: Optional[str] = None, *, param: Optional[str] = None) -> None:
        super().__init__(message, detail={"param": param})


class ActiveStrategyExistsError(ConflictError):
    """已有一条活跃策略（每人同时最多 1 个）。

    ★ 单独一个码而不复用 CONFLICT：前端要据此把三张卡片的按钮都改成
      “已有运行中的策略”并给出跳到面板的链接 —— CONFLICT 太宽，
      前端无法分辨这是“重复创建”还是别的冲突。
    """

    code: str = ErrorCode.ACTIVE_STRATEGY_EXISTS
    message: str = "你已有一条运行中的策略，请先停止后再创建"


class StrategyCannotStartError(AppException):
    """当前状态不允许启动 / 恢复。

    ★ 单独一个码：需要告诉玩家**当前是什么状态、哪些状态才能启动**，
      否则他会反复点“启动”而不知道为什么没反应。
    """

    code: str = ErrorCode.STRATEGY_CANNOT_START
    message: str = "当前状态不允许启动该策略"
    status_code: int = status.HTTP_400_BAD_REQUEST

    def __init__(
        self,
        message: Optional[str] = None,
        *,
        status_value: Optional[str] = None,
    ) -> None:
        super().__init__(message, detail={"status": status_value})


class PoolTooSmallError(AppException):
    """池子余额不足以启动（要求 ≥ 单次算力 × 2）。

    ★ 为什么要求 × 2 而不是 × 1：
      只够一次的话，启动后**第一分钟**扣完就立刻 insufficient_funds ——
      玩家会看到“刚点启动就变红”，以为是 bug。
      要求两次是让“启动”这个动作至少能持续两分钟，行为可预期。
    """

    code: str = ErrorCode.POOL_TOO_SMALL
    message: str = "策略池余额不足，至少需要单次算力的 2 倍才能启动"
    status_code: int = status.HTTP_400_BAD_REQUEST

    def __init__(
        self,
        message: Optional[str] = None,
        *,
        pool: Optional[float] = None,
        required: Optional[float] = None,
    ) -> None:
        super().__init__(message, detail={"pool": pool, "required": required})


class StrategyHasPositionError(AppException):
    """策略还有未平的仓，不允许出金 / 停止。

    ★ 为什么必须拦：
      · 出金后再平仓，盈亏回到池子 —— 池子可能变成负数，而那笔仓已经没人管；
      · 停止时留着仓，玩家既不能手动平（策略仓禁止手动）也不能再让 AI 平，
        等于一笔仓永远挂在账户里。两种都是“钱卡住了且无法自救”。
    """

    code: str = ErrorCode.STRATEGY_HAS_POSITION
    message: str = "策略还有未平的持仓，请先等策略平仓后再操作"
    status_code: int = status.HTTP_400_BAD_REQUEST


# ===========================================================================
# 账号重置异常
# ===========================================================================
class AccountResetNotAllowedError(AppException):
    """当前状态不允许重置账号。

    ⚠️ 本类的拦截条件**已变更**（详见下方"裁定变更"），不要照旧设计理解它：

    【旧规则（已废弃）】
      「必须已资不抵债（余额 < 0）才能重置」。
      当时的担忧是：若任何时候都能重置，玩家一亏损就点「重新开始」把亏损抹掉，
      等于一个无成本的撤销键。

    【新规则（现行，用户已确认）】
      **随时可以重置**，唯一例外是**已被运营封禁（banned）**。

    【旧规则为何是错的】（用户的理由，已被采纳 —— 值得记下来）
      「只有资不抵债才能重置」会**诱导玩家为了重开而故意爆仓**。
      而本项目的教育目的正是「看清杠杆的后果」，
      一条规则反过来鼓励玩家去爆仓，与设计初衷直接相背。
      而且用户最初的需求写的就是「随时可重置」，旧规则是我自己加的限制。

    【重置的代价仍很重，所以不会变成「随便按」】
      余额回到初始资金、全部持仓被清、全部欠款免除、
      导出的资金榜名次归零 —— 相当于把这一局抹掉重来。
      对玩家来说这本身就是足够大的代价（成就与历史结算单保留）。
    """

    code: str = ErrorCode.RESET_NOT_ALLOWED
    message: str = "当前账号无法重置"
    status_code: int = status.HTTP_400_BAD_REQUEST

    def __init__(
        self,
        message: Optional[str] = None,
        *,
        reason: Optional[str] = None,
        banned: Optional[bool] = None,
    ) -> None:
        """
        :param reason: 拒绝原因代码（目前只有 'banned'），供前端分支提示
        :param banned: 是否因封禁导致（与 reason 重复但更好读）
        """
        super().__init__(message, detail={"reason": reason, "banned": banned})


# ===========================================================================
# 全局异常处理器
# ===========================================================================
def _response_headers() -> Dict[str, str]:
    """把当前 request_id 回传给前端，便于排查线上问题。"""
    return {REQUEST_ID_HEADER: get_request_id()}


async def app_exception_handler(request: Request, exc: AppException) -> JSONResponse:
    """业务异常处理器：4xx 记为 warning，5xx 记为 error 并带堆栈。

    例外：exc.expected = True（预期内的降级，如依赖不可用）即使是 5xx，
    也只记 WARNING 且不打堆栈 —— 否则每次请求都喷一整套 Traceback，
    既刷屏又会把「依赖挂了」误报成「代码 bug」。
    """
    is_server_error = exc.status_code >= 500
    is_noisy = is_server_error and not exc.expected
    log = logger.error if is_noisy else logger.warning
    log(
        "业务异常 %s %s -> %s(%s): %s",
        request.method,
        request.url.path,
        exc.code,
        exc.status_code,
        exc.message,
        exc_info=is_noisy,
    )
    return JSONResponse(
        status_code=exc.status_code,
        content=exc.to_dict(),
        headers=_response_headers(),
    )


async def validation_exception_handler(
    request: Request, exc: RequestValidationError
) -> JSONResponse:
    """请求参数校验失败（Pydantic）→ 422。"""
    errors = [
        {
            "field": ".".join(str(part) for part in err.get("loc", ())),
            "message": err.get("msg", ""),
            "type": err.get("type", ""),
        }
        for err in exc.errors()
    ]
    logger.warning(
        "参数校验失败 %s %s: %s", request.method, request.url.path, errors
    )
    return JSONResponse(
        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
        content={
            "code": ErrorCode.VALIDATION_ERROR,
            "message": "请求参数不合法",
            "detail": {"errors": errors},
        },
        headers=_response_headers(),
    )


async def http_exception_handler(
    request: Request, exc: StarletteHTTPException
) -> JSONResponse:
    """Starlette / FastAPI 的 HTTPException → 统一响应体。"""
    code_by_status: Dict[int, str] = {
        status.HTTP_401_UNAUTHORIZED: ErrorCode.AUTH_FAILED,
        status.HTTP_403_FORBIDDEN: ErrorCode.FORBIDDEN,
        status.HTTP_404_NOT_FOUND: ErrorCode.NOT_FOUND,
        status.HTTP_409_CONFLICT: ErrorCode.CONFLICT,
        status.HTTP_429_TOO_MANY_REQUESTS: ErrorCode.RATE_LIMITED,
    }
    code = code_by_status.get(exc.status_code, ErrorCode.HTTP_ERROR)
    if exc.status_code >= 500:
        logger.error("%s %s -> HTTP %s", request.method, request.url.path, exc.status_code)
    return JSONResponse(
        status_code=exc.status_code,
        content={"code": code, "message": str(exc.detail), "detail": None},
        headers=_response_headers(),
    )


async def sqlalchemy_integrity_error_handler(
    request: Request, exc: IntegrityError
) -> JSONResponse:
    """数据库唯一约束 / 外键约束冲突 → 409（常见于并发写入）。"""
    logger.error(
        "数据库完整性约束冲突 %s %s: %s", request.method, request.url.path, exc.orig
    )
    return JSONResponse(
        status_code=status.HTTP_409_CONFLICT,
        content={
            "code": ErrorCode.CONFLICT,
            "message": "数据冲突，请刷新后重试",
            # 生产环境不暴露底层 SQL 细节
            "detail": None if settings.is_production else {"error": str(exc.orig)},
        },
        headers=_response_headers(),
    )


async def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    """兜底处理器：任何未捕获异常 → 500，并记录完整堆栈。"""
    logger.exception("未处理异常 %s %s", request.method, request.url.path)
    return JSONResponse(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        content={
            "code": ErrorCode.INTERNAL_ERROR,
            "message": "服务器内部错误，请稍后重试",
            "detail": None if settings.is_production else {"error": repr(exc)},
        },
        headers=_response_headers(),
    )


async def database_connectivity_handler(request: Request, exc: Exception) -> JSONResponse:
    """数据库**连接类**异常（断连/超时）→ 503，并顺手触发熔断。

    这是运行期间才发现 DB 挂掉的第一现场：熔断器此时还是关闭的，
    真正的连接尝试在这里失败。把异常映射为 503（而不是 500）并标记熔断，
    后续请求就会被 api/deps.get_db 在入口处**零开销**拒绝。
    """
    from app.core.db_guard import mark_db_unavailable

    mark_db_unavailable(exc)
    logger.warning(
        "数据库连接异常 %s %s → 503（已触发熔断，后续请求将快速失败）: %s",
        request.method,
        request.url.path,
        exc,
    )
    return JSONResponse(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        content={
            "code": ErrorCode.DATABASE_UNAVAILABLE,
            "message": "数据库暂时不可用，请稍后重试",
            "detail": None if settings.is_production else {"error": repr(exc)},
        },
        headers=_response_headers(),
    )


def register_exception_handlers(app: FastAPI) -> None:
    """在 FastAPI 应用上注册全部异常处理器（由 main.py 调用）。

    注册顺序不影响匹配：FastAPI 按异常类型精确匹配，Exception 仅作兜底。
    """
    app.add_exception_handler(AppException, app_exception_handler)  # type: ignore[arg-type]
    app.add_exception_handler(RequestValidationError, validation_exception_handler)  # type: ignore[arg-type]
    app.add_exception_handler(StarletteHTTPException, http_exception_handler)  # type: ignore[arg-type]
    app.add_exception_handler(IntegrityError, sqlalchemy_integrity_error_handler)  # type: ignore[arg-type]
    # 连接类异常（断连/超时）→ 503 + 熔断。
    # 注意不能注册 OSError（太宽）；只注册 SQLAlchemy 的连接/断开类异常。
    for exc_type in (OperationalError, InterfaceError, DisconnectionError):
        app.add_exception_handler(exc_type, database_connectivity_handler)  # type: ignore[arg-type]
    app.add_exception_handler(TimeoutError, database_connectivity_handler)  # type: ignore[arg-type]
    app.add_exception_handler(Exception, unhandled_exception_handler)
    logger.debug("全局异常处理器已注册")

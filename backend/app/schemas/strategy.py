# 文件路径: backend/app/schemas/strategy.py
# 用途: AI 量化策略的请求 / 响应模型。
#
# 设计说明
# ------------------------------------------------------------------
# 【参数为什么用 Dict[str, Any] 而不是逐字段建模】
#   三种策略的参数集合互不相同（T1 有 short_sensitivity，T2 没有），
#   而且**新增一个策略不应该需要改 schema**。
#   所以 params 走开放字典，由 services.strategy_engine 的 PARAMS_META 做校验 ——
#   那份元信息同时也会下发给前端渲染表单，是**同一份真源**。
#   ⚠️ 代价：pydantic 不会替我们拦住“多传了一个未知 key”。为此
#      strategy_engine 在构造策略实例时只取 param_keys 里的键，
#      未知键会被**静默丢弃**（而不是报错）—— 这是刻意的：
#      旧前端 + 新后端时，多传一个已废弃的参数不该让玩家无法创建策略。
#
# 【金额一律用 Money 注解】
#   项目统一口径：Decimal → JSON 数字（见 schemas/common.py 的说明）。
#   用 float 会丢精度，用 str 会让前端无法直接参与运算。

from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field

from app.schemas.common import Money, OrmModel

__all__ = [
    "StrategyParamMeta",
    "StrategyMarketItem",
    "StrategyMarketResponse",
    "StrategyUnlockRequest",
    "StrategyCreateRequest",
    "StrategyAmountRequest",
    "StrategyParamsUpdateRequest",
    "StrategyPasswordRequest",
    "StrategyOut",
    "StrategyLogOut",
    "StrategyDetailResponse",
    "StrategyActionResponse",
    "StrategyIncomeSummary",
]


# ===========================================================================
# 参数元信息
# ===========================================================================
class StrategyParamMeta(BaseModel):
    """一个参数的元信息（前端据它渲染滑条；后端据它校验）。

    ★ min/max/default 用 float 而不是 Decimal：
      它们**不参与任何计算**，只用于渲染表单与显示范围。
      用 float 可以让前端直接绑定到 `el-slider` 的 :min/:max，不必转字符串。
    """

    key: str = Field(description="参数 key（英文，稳定标识）")
    label: str = Field(description="中文标签（展示用）")
    unit: str = Field(default="", description="单位（分钟 / 倍 / % / 空）")
    min: float = Field(description="最小值（含）")
    max: float = Field(description="最大值（含）")
    default: float = Field(description="默认值")
    step: float = Field(default=1, description="步长")
    kind: str = Field(default="float", description="int / float（决定前端用整数滑条还是小数）")


# ===========================================================================
# 策略市场
# ===========================================================================
class StrategyMarketItem(BaseModel):
    """策略市场的一张卡片。"""

    code: str
    name: str = Field(description="AI 名称，如「AI 趋势感知引擎」")
    tier: str = Field(description="T1 / T2 / T3")
    unlock_cost: Money = Field(description="解锁价（0 = 免费）")
    cost_per_call: Money = Field(description="单次算力（点/分钟）")
    tagline: str = Field(default="", description="一句话简介")
    self_statement: str = Field(default="", description="AI 自述（引号内文案）")
    params_meta: List[StrategyParamMeta] = Field(default_factory=list)
    #: 当前用户是否已解锁
    unlocked: bool = Field(default=False)
    #: 当前用户已有的活跃策略 ID（没有则为 null）。
    #: ★ 注意：这是**全局值**，三张卡片上的取值相同（同一个人最多只有 1 个活跃策略）。
    #:   要判断"这张卡片对应的策略是不是我的活跃策略"，请看 active_strategy_code。
    active_strategy_id: Optional[int] = Field(
        default=None, description="当前用户已有的活跃策略 ID（没有则为 null）"
    )
    #: 当前用户活跃策略的**策略代码**（如 dual_ma；没有则为 null）。
    #:
    #: ★★ 为什么必须单独给这个字段（2026-10-18，A298）
    #:   只有 active_strategy_id 时，前端知道"我有一个活跃策略"，
    #:   却**无法知道它属于哪张卡片** —— 因为 id 是三张卡共用的同一个值。
    #:   结果是市场页只能把三张卡的按钮**全部**置灰（"已有运行中的策略"），
    #:   玩家因此**完全没有入口**进入运行面板（入金/暂停/停止都进不去）。
    #:   这正是本次线上反馈的症状：三张卡全灰、无法操作。
    #:   本字段让前端能精确判断"哪一张卡片该变成『管理此策略』"。
    active_strategy_code: Optional[str] = Field(
        default=None, description="当前用户活跃策略的策略代码（没有则为 null）"
    )


class StrategyMarketResponse(BaseModel):
    """策略市场列表。

    ★ 与 /api/symbols 等一致用对象包一层（见 A34 裁定）：
      以后要加「每人最多 1 个」这类全局信息时不必改响应形状。
    """

    strategies: List[StrategyMarketItem]


# ===========================================================================
# 请求体
# ===========================================================================
class StrategyUnlockRequest(BaseModel):
    """解锁策略（需要二次密码）。"""

    strategy_code: str = Field(min_length=1, max_length=32)
    password: str = Field(min_length=1, max_length=128, description="登录密码（二次确认）")


class StrategyCreateRequest(BaseModel):
    """创建策略实例。"""

    strategy_code: str = Field(min_length=1, max_length=32)
    params: Dict[str, Any] = Field(
        default_factory=dict,
        description="策略参数（英文 key）。缺省项会用 PARAMS_META 的默认值补齐。",
    )
    password: str = Field(min_length=1, max_length=128)


class StrategyAmountRequest(BaseModel):
    """入金 / 出金（需要二次密码）。"""

    amount: Money = Field(gt=0, description="金额（点）；必须为正")
    password: str = Field(min_length=1, max_length=128)


class StrategyParamsUpdateRequest(BaseModel):
    """修改参数（仅 paused 状态允许）。

    ★ 为什么不要求密码：改参数不涉及资金流动，也不改变池子余额。
      而暂停状态本身已经是玩家的主动操作 —— 再要一次密码会让人以为
      “改个滑条也要验证”，从而习惯性地输入密码（降低对密码弹窗的敏感度）。
      涉及钱的操作（入金 / 出金 / 解锁 / 创建）才要密码。
    """

    params: Dict[str, Any] = Field(default_factory=dict)


class StrategyPasswordRequest(BaseModel):
    """只需二次密码的操作（目前只有「强制平仓」）。

    ★ 为什么强制平仓要密码（2026-10-18，A302）
      它会**立即按市价兑现**策略仓的浮亏/浮盈，且会打乱 AI 的持仓节奏：
      这是不可撤销的资金动作（没有任何“撤销平仓”的接口）。
      与入金 / 出金 / 解锁 / 创建的敏感度同级 —— 而这四个都要密码。

    ★ 为什么不复用 StrategyAmountRequest：那个的 amount 是必填且 gt=0。
      若强行复用，前端为了发一个“平仓”请求得编一个假金额（例如 1），
      而那个字段在后端根本不会被读 —— 下一个人会以为金额有意义。
    """

    password: str = Field(min_length=1, max_length=128, description="登录密码（二次确认）")


# ===========================================================================
# 响应体
# ===========================================================================
class StrategyIncomeSummary(BaseModel):
    """池子余额的构成（用于面板上的「合计校验」）。

    ★★ 为什么把这个算式**由后端算好下发**，而不是让前端自己拼：
      面板要显示
          余额 = 入金 − AI 消耗 + 交易盈亏 − 占用保证金
      而「入金总额」这个量前端**无法自己得到**（它等于 初始入金 + 历次入金 − 历次出金，
      系统没有单独记这个数）。若前端用 `margin_pool + ...` 反推，
      它会得到一个**恒等式**（左右必然相等），于是这个“校验”永远显示通过 ——
      一个永远通过的校验等于没有校验。
      后端这里算的是**独立量**（deposited_total 由流水推导），
      两边不一致时才是真正的信号。
    """

    deposited_total: Money = Field(description="累计净入金（初次入金 + 后续入金 − 出金）")
    ai_cost: Money = Field(description="累计 AI 算力消耗（正数）")
    trading_pnl: Money = Field(description="累计交易盈亏（可正可负）")
    occupied_margin: Money = Field(description="当前占用保证金（策略仓）")
    pool_balance: Money = Field(description="当前池子余额")


class StrategyOut(OrmModel):
    """策略实例的详情。"""

    id: int
    strategy_code: str
    name: str = Field(default="", description="AI 名称（由代码映射，不落库）")
    tier: str = Field(default="")
    status: str = Field(description="idle/running/paused/stopped/liquidated/insufficient_funds")
    params: Dict[str, Any] = Field(default_factory=dict)
    margin_pool: Money
    cumulative_ai_cost: Money
    cumulative_pnl: Money
    occupied_margin: Money = Field(default=0, description="当前策略仓占用保证金")
    position_snapshot: Optional[Dict[str, Any]] = None
    last_signal_at: Optional[datetime] = None
    last_run_at: Optional[datetime] = None
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None
    #: 该策略的「单次算力」，面板上要显示“启动后每分钟消耗 X 点”
    cost_per_call: Money = Field(default=0)
    #: 是否还能启动（前端据此禁用按钮，避免玩家点了才看到错误）
    can_start: bool = Field(default=False)


class StrategyLogOut(OrmModel):
    """一条运行日志。"""

    id: int
    kind: str
    message: str
    detail: Optional[Dict[str, Any]] = None
    created_at: Optional[datetime] = None


class StrategyDetailResponse(BaseModel):
    """策略详情 + 占位汇总 + 最近日志。

    ★ 三者一次返回，是为了让运行面板**只发一个请求**。
      面板每 10 秒刷新一次；拆成三个接口会让三份数据在时间上错开，
      出现「日志已经显示平仓了，但占用保证金还是旧值」这种一秒钟的谎言。
    """

    strategy: StrategyOut
    income: StrategyIncomeSummary
    logs: List[StrategyLogOut] = Field(default_factory=list)


class StrategyActionResponse(BaseModel):
    """状态变更类操作的统一响应（start / pause / resume / stop / deposit / withdraw）。

    ★ 为什么不返回 204：前端需要立刻拿到**新的状态与余额**来更新面板，
      再发一次 GET 会让界面闪一下旧值（尤其是入金后的池子余额）。
    """

    strategy: StrategyOut
    message: str = Field(default="", description="给玩家看的一句话")

# 文件路径: backend/app/services/strategy_engine.py
# 用途: AI 量化策略的**纯逻辑层** —— 输入 K 线，输出信号。不碰数据库、不碰 Redis、不发网络请求。
#
# 设计说明
# ------------------------------------------------------------------
# 【为什么必须是纯函数层】
#   策略是这个系统里**唯一一处「数学会直接变成钱」**的地方。
#   把它和 DB / 调度 / WebSocket 揉在一起，会出现两种很难查的 bug：
#     ① 想测一个信号，必须先造一个库、造一条 Redis 连接、清空缓存；
#     ② 线上「AI 为什么在这里平仓」无从复现 —— 因为输入里混着时间、随机数、余额。
#   拆开之后：一条信号的计算只由 (K 线, 当前价, 有无持仓) 决定，
#   同样的输入永远得到同样的输出，可以直接拿生产日志里的 K 线回放。
#
# 【数值类型：全程 Decimal】
#   项目铁律是「数值用 Decimal，不用 float」。本文件严格遵循：
#     · K 线收盘价、当前价、均值、标准差、综合分、仓位比例全部是 Decimal；
#     · 唯一出现 float 的地方是**参数元信息**（PARAMS_META 里的 min/max/default）——
#       它们要原样序列化成 JSON 给前端渲染滑条，不参与任何计算。
#   ⚠️ 标准差不能直接对 Decimal 用 math.sqrt（会先转 float）。
#      本文件用 Decimal.sqrt()（Python 3.3+ 支持），误差在量化位数内可控。
#
# 【为什么 compute() 必须知道「当前有没有仓」】
#   策略需求里三套逻辑都写成了「若… 且**无策略仓** -> buy」「若… 且**有策略仓** -> sell」。
#   也就是说：同一个行情，有没有仓会得到**不同**的信号。
#   而需求原文给的签名是 `compute(candles, current_price)` —— 少一个入参。
#   照原文实现，函数只能假设“永远没仓”（于是永远只会 buy、永不平仓）
#   或者“永远有仓”（于是永远不会开仓）。两种都不对，而且都不会报错。
#   ⇒ 因此本实现增加了 `has_position` 关键字参数（默认 False）。
#     这是一个**必须报告的偏离**：不是自由发挥，而是原文的签名无法表达原文的规则。
#
# 【为什么参数要用英文 key】
#   中文 key 会在这些地方带来麻烦：日志 grep、前端 URL、JSONB 字段名、
#   以及最要命的 —— 一旦有人把「短期敏感度」写成「短期敏感度值」，库里就同时有两条。
#   英文 key 是稳定标识，中文标签只在前端做展示映射（utils/strategyLabels.ts）。

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, ClassVar, Dict, List, Mapping, Optional, Sequence

__all__ = [
    "Signal",
    "StrategyBase",
    "DualMAStrategy",
    "BollingerStrategy",
    "MultiFactorStrategy",
    "STRATEGIES",
    "STRATEGY_META",
    "STRATEGY_CODES",
    "get_strategy_class",
    "get_strategy_meta",
    "validate_params",
    "StrategyParamError",
    "SIGNAL_BUY",
    "SIGNAL_SELL",
    "SIGNAL_HOLD",
]


# ===========================================================================
# 常量
# ===========================================================================
SIGNAL_BUY: str = "buy"
SIGNAL_SELL: str = "sell"
SIGNAL_HOLD: str = "hold"

#: 量化位数的统一口径。
#:
#: ★ 为什么是 4 位而不是更多：与 positions / strategies 表的 `NUMERIC(18, 4)` 一致。
#:   计算中间值保留更多位没有意义 —— 它最终要落到 4 位小数的列里，
#:   而且**多出来的位会让同一笔单在“引擎算的”与“库里存的”之间产生假的差异**，
#:   排查时看起来像算错了。
QUANT = Decimal("0.0001")

#: 「无持仓」时 target_pct 的占位值。取 0 而不是 None：
#: 下游（runner）只需要判 action，用 Decimal 能避免一次 None 检查。
_ZERO = Decimal("0")


class StrategyParamError(ValueError):
    """策略参数不合法（越界 / 缺字段 / 类型不对）。

    继承 ValueError 而不是 AppException：
    ★ 本文件是**纯逻辑层**，不该依赖 HTTP 语义（AppException 带 status_code）。
      API 层捕获它之后再包成 PARAMS_INVALID —— 这样同一份校验逻辑
      既能在 API 用，也能在 runner 用，还能直接给测试用。
    """


# ===========================================================================
# 信号
# ===========================================================================
@dataclass(frozen=True)
class Signal:
    """一次 AI 分析的结果。

    :param action:     buy / sell / hold（**只看它决定要不要下单**）
    :param reason:     给玩家看的中文说明（写进 strategy_logs.message）
    :param target_pct: 仅 buy 有意义 —— 建议的仓位比例（0~1，已按 position_pct/100 折算）
    :param detail:     结构化明细（指标值），供排查与前端展示

    ★ 为什么要返回 reason 而不只返回 buy/sell：
      运行面板的「AI 分析日志」要回答「它为什么不动」。
      只返回 hold 的话，玩家看到的是一排「无操作」，无法判断 AI 是**在看**
      还是**坏了** —— 而这两件事对玩家的决策完全不同
      （前者该等，后者该停掉它）。
    """

    action: str
    reason: str
    target_pct: Decimal = _ZERO
    detail: Dict[str, Any] = field(default_factory=dict)

    @property
    def is_buy(self) -> bool:
        return self.action == SIGNAL_BUY

    @property
    def is_sell(self) -> bool:
        return self.action == SIGNAL_SELL

    @property
    def is_hold(self) -> bool:
        return self.action == SIGNAL_HOLD


# ===========================================================================
# 工具函数（纯 Decimal）
# ===========================================================================
def _to_decimal(value: Any) -> Decimal:
    """把任意数值安全地转成 Decimal（None / 非法值 → 0）。

    ★ 为什么不直接用 Decimal(str(value))：
      float 会走 str 再转，而 str(0.1) 是 '0.1'（这没问题），
      但 str(1e-05) 是 '1e-05' —— Decimal 能吃，但某些环境（老解释器）对
      科学计数法表现不一致。本项目的输入只可能是 Decimal / int / str，
      float 只在测试里出现，统一走 str 转换已经够用。
    """
    if value is None:
        return _ZERO
    if isinstance(value, Decimal):
        return value
    try:
        return Decimal(str(value))
    except Exception:  # noqa: BLE001 - 非法值不应让整个策略崩掉
        return _ZERO


def _quantize(value: Decimal) -> Decimal:
    """按统一口径量化（见 QUANT 的说明）。"""
    return value.quantize(QUANT)


def _mean(values: Sequence[Decimal]) -> Decimal:
    """算术平均。空序列返回 0（调用方已保证非空，这里是防御）。"""
    if not values:
        return _ZERO
    return _quantize(sum(values, _ZERO) / Decimal(len(values)))


def _stdev(values: Sequence[Decimal]) -> Decimal:
    """**总体**标准差（除以 N）。

    ★ 为什么用总体标准差（pstdev）而不是样本标准差（stdev, 除以 N-1）：
      布林带在金融里的标准定义用的是总体标准差（价格的“离散程度”是对
      这 N 个观测的完整描述，不是从更大总体里抽样来估计）。
      用错在 N 小时差别明显：N=20 时样本标准差大 ~2.6%，
      会让上下轨变宽、买点变少。这种偏差**不会报错**，只会让策略“行为不同”。
    ★ 必须用 Decimal.sqrt()：math.sqrt 会先转成 float，在大数（班级总分 600）
      上会损失精度，而且违反项目铁律。
    """
    if not values:
        return _ZERO
    avg = sum(values, _ZERO) / Decimal(len(values))
    variance = sum(((v - avg) ** 2 for v in values), _ZERO) / Decimal(len(values))
    if variance <= 0:
        return _ZERO
    return _quantize(variance.sqrt())


def _clamp(value: Decimal, low: Decimal, high: Decimal) -> Decimal:
    """把值夹到 [low, high]。"""
    return max(low, min(high, value))


def _closes(candles: Sequence[Mapping[str, Any]]) -> List[Decimal]:
    """从 K 线里取收盘价序列（升序）。

    ★ 兼容两种键名：`c`（后端 market.get_kline 的原生格式）
      与 `close`（需求原文用的格式）。两种都接受是刻意的 ——
      上游换过一次形状，若这里写死 `c`，一旦有人传 `close` 进来
      就会得到一串 0，而策略会“正常”地算出 hold。静默、且看起来完全合理。
    """
    out: List[Decimal] = []
    for bar in candles:
        raw = bar.get("c", bar.get("close"))
        out.append(_to_decimal(raw))
    return out


# ===========================================================================
# 参数元信息（前端渲染表单 + 后端校验的**同一份真源**）
# ===========================================================================
#: 参数定义：key -> {label, unit, min, max, default, step, kind}
#:
#: ★ 为什么 min/max/default 写在这里而不是前端也写一份：
#:   前端写死范围、后端也写死范围，两边一改就漂（本项目已有 S5/S8 教训）。
#:   `/api/strategy/market` 会把这份元信息原样下发，前端据它渲染滑条 ——
#:   前端**不需要**知道任何具体数字。
PARAMS_META: Dict[str, Dict[str, Any]] = {
    "short_sensitivity": {
        "label": "短期敏感度",
        "unit": "分钟",
        "min": 3,
        "max": 15,
        "default": 5,
        "step": 1,
        "kind": "int",
    },
    "long_horizon": {
        "label": "长期视野",
        "unit": "分钟",
        "min": 15,
        "max": 60,
        "default": 20,
        "step": 1,
        "kind": "int",
    },
    "lookback_window": {
        "label": "回看窗口",
        "unit": "分钟",
        "min": 10,
        "max": 60,
        "default": 20,
        "step": 1,
        "kind": "int",
    },
    "vol_tolerance": {
        "label": "波动容忍度",
        "unit": "倍",
        "min": 1.5,
        "max": 3.0,
        "default": 2.0,
        "step": 0.1,
        "kind": "float",
    },
    "trend_weight": {
        "label": "趋势权重",
        "unit": "",
        "min": 0.0,
        "max": 1.0,
        "default": 0.4,
        "step": 0.05,
        "kind": "float",
    },
    "momentum_weight": {
        "label": "动量权重",
        "unit": "",
        "min": 0.0,
        "max": 1.0,
        "default": 0.3,
        "step": 0.05,
        "kind": "float",
    },
    "vol_threshold": {
        "label": "波动过滤阈值",
        "unit": "",
        "min": 0.001,
        "max": 0.01,
        "default": 0.003,
        "step": 0.001,
        "kind": "float",
    },
    "position_pct": {
        "label": "仓位比例",
        "unit": "%",
        "min": 0,
        "max": 100,
        "default": 50,
        "step": 5,
        "kind": "float",
    },
}


def _coerce_param(key: str, raw: Any) -> Decimal:
    """把一个参数值规范化并做范围校验。

    :raises StrategyParamError: 缺字段 / 非数值 / 越界

    ★ int 型参数（分钟）必须真的是整数：
      玩家传 5.5 分钟的「短期敏感度」，会被用来取最近 5.5 根 K 线 ——
      切片 `closes[-5.5:]` 会直接 TypeError。在入口拦掉比让它在
      每分钟一次的调度里反复抛异常好得多（后者会刷满日志且策略永远跑不起来）。
    """
    spec = PARAMS_META.get(key)
    if spec is None:  # pragma: no cover - 只有代码写错才会到这里
        raise StrategyParamError(f"未知参数 {key!r}")

    if raw is None:
        raise StrategyParamError(f"缺少参数 {key}（{spec['label']}）")

    try:
        value = Decimal(str(raw))
    except Exception as exc:  # noqa: BLE001
        raise StrategyParamError(f"参数 {key}（{spec['label']}）不是数值：{raw!r}") from exc

    if spec["kind"] == "int":
        if value != value.to_integral_value():
            raise StrategyParamError(
                f"参数 {key}（{spec['label']}）必须是整数，收到 {value}"
            )

    low = Decimal(str(spec["min"]))
    high = Decimal(str(spec["max"]))
    if value < low or value > high:
        raise StrategyParamError(
            f"参数 {key}（{spec['label']}）超出范围 [{spec['min']}, {spec['max']}]，收到 {value}"
        )
    return value


# ===========================================================================
# 策略基类
# ===========================================================================
class StrategyBase(ABC):
    """策略基类。

    ★ 子类只需要实现三件事：`code`、`validate_params()`、`compute()`、`required_candles()`。
      其余（参数默认值填充、K 线不足的兜底、异常保护）都在基类里做一次。
    """

    #: 策略代码（与 strategy_code 列、前端 URL 一致）
    code: ClassVar[str] = ""
    #: 中文名（展示用；与 API 下发的 name 同源）
    name: ClassVar[str] = ""
    #: 该策略用到的参数 key（顺序 = 前端表单顺序）
    param_keys: ClassVar[tuple[str, ...]] = ()

    def __init__(self, params: Optional[Mapping[str, Any]] = None) -> None:
        """构造策略实例（参数会被填充默认值并校验）。

        ★ 构造时**立即校验**，而不是等第一次 compute：
          一个参数越界的策略在创建时就该被拒绝（400 PARAMS_INVALID），
          而不是先创建成功、然后在每分钟的调度里静默地算出一个错的值。
        """
        merged = self.default_params()
        if params:
            merged.update({k: v for k, v in params.items() if k in self.param_keys})
        self.validate_params(merged)
        # 统一转成 Decimal（内部计算全部用 Decimal）
        self.params: Dict[str, Decimal] = {
            key: _coerce_param(key, merged[key]) for key in self.param_keys
        }

    # ------------------------------------------------------------------
    # 参数
    # ------------------------------------------------------------------
    @classmethod
    def default_params(cls) -> Dict[str, Any]:
        """按 PARAMS_META 的 default 生成默认参数表。"""
        return {key: PARAMS_META[key]["default"] for key in cls.param_keys}

    @classmethod
    def validate_params(cls, params: Mapping[str, Any]) -> None:
        """校验参数（范围 / 类型 / 必填）。

        :raises StrategyParamError: 任一参数不合法

        子类可覆盖以添加**跨参数**的约束（例如 T1 要求 短期 < 长期）。
        """
        for key in cls.param_keys:
            _coerce_param(key, params.get(key))

    @classmethod
    def params_meta(cls) -> List[Dict[str, Any]]:
        """本策略的参数元信息（下发给前端渲染表单）。"""
        out: List[Dict[str, Any]] = []
        for key in cls.param_keys:
            item = {"key": key, **PARAMS_META[key]}
            out.append(item)
        return out

    # ------------------------------------------------------------------
    # 计算
    # ------------------------------------------------------------------
    @abstractmethod
    def required_candles(self) -> int:
        """至少需要多少根 K 线才能算（不足则 runner 应跳过并记日志）。"""

    @abstractmethod
    def compute(
        self,
        candles: Sequence[Mapping[str, Any]],
        current_price: Any,
        *,
        has_position: bool = False,
    ) -> Signal:
        """核心：给 K 线与当前价，返回一个信号。

        :param candles:      1 分钟 K 线，**时间升序**，最后一个是最新一根
        :param current_price: 当前价（用来判断布林带突破与算手数）
        :param has_position:  当前是否已有策略仓（见文件头关于这个参数的说明）
        """

    # ------------------------------------------------------------------
    # 内部工具
    # ------------------------------------------------------------------
    def _insufficient(self, need: int, got: int) -> Signal:
        """K 线不足时的统一信号。

        ★ 返回 hold 而不是抛异常：刚启动时 K 线必然不足（Redis 里还没攒够），
          抛异常会让 runner 每分钟都记一条 error —— 而这不是错误，
          它只是“还没准备好”。用 hold + 一句明确的 reason，
          玩家在日志里看到的是「K 线不足（需要 21 根，当前 8 根），等待」，
          而不是一条红色错误。
        """
        return Signal(
            action=SIGNAL_HOLD,
            reason=f"K 线数据不足（需要 {need} 根，当前 {got} 根），等待",
            detail={"need": need, "got": got},
        )

    def _position_pct(self) -> Decimal:
        """把 position_pct（0~100）折算成 0~1 的比例。"""
        return _quantize(self.params["position_pct"] / Decimal("100"))


# ===========================================================================
# T1 · 双均线（dual_ma）
# ===========================================================================
class DualMAStrategy(StrategyBase):
    """T1 · 双均线趋势跟随。

    规则（需求原文）：
      fast_ma = 最近 short_sensitivity 根收盘价均值
      slow_ma = 最近 long_horizon 根收盘价均值
      fast_ma > slow_ma × (1 + 0.001)    且无仓 → buy
      fast_ma < slow_ma × (1 − 0.001)    且有仓 → sell（全平）
      否则 → hold

    ★★ 关于那个 0.001（0.1%）死区：
      它不是“精度容差”，而是**防抖**。价格在两条均线几乎重合时会来回穿越，
      没有死区就会在每一分钟都发出 buy/sell 交替信号 —— 每次都要交两笔手续费，
      而 AI 实际上什么观点都没有。0.1% 是一个刻意的“沉默阈值”：
      趋势不够明确时，不说话比乱说话好。
    """

    code: ClassVar[str] = "dual_ma"
    name: ClassVar[str] = "AI 趋势感知引擎"
    param_keys: ClassVar[tuple[str, ...]] = (
        "short_sensitivity",
        "long_horizon",
        "position_pct",
    )

    #: 死区比例（0.1%）
    DEAD_ZONE: ClassVar[Decimal] = Decimal("0.001")

    @classmethod
    def validate_params(cls, params: Mapping[str, Any]) -> None:
        super().validate_params(params)
        short = _coerce_param("short_sensitivity", params.get("short_sensitivity"))
        long_ = _coerce_param("long_horizon", params.get("long_horizon"))
        # ★ 跨参数约束：短期视野必须**真的短于**长期视野。
        #   不校验的话，「短期 30 / 长期 20」会让均线交叉失去意义
        #   （两条线永远同一个方向、几乎重合）→ 策略永远 hold 或永远在同一侧，
        #   而玩家会以为自己参数调错了、反复试 —— 其实是配置本身矛盾。
        if short >= long_:
            raise StrategyParamError(
                f"短期敏感度（{short}）必须小于长期视野（{long_}）"
            )

    def required_candles(self) -> int:
        # +1：需求原文写的是「最近 max(short, long) + 1 根」
        return int(self.params["long_horizon"]) + 1

    def compute(
        self,
        candles: Sequence[Mapping[str, Any]],
        current_price: Any,
        *,
        has_position: bool = False,
    ) -> Signal:
        closes = _closes(candles)
        need = self.required_candles()
        if len(closes) < need:
            return self._insufficient(need, len(closes))

        short_n = int(self.params["short_sensitivity"])
        long_n = int(self.params["long_horizon"])

        fast_ma = _mean(closes[-short_n:])
        slow_ma = _mean(closes[-long_n:])

        upper = slow_ma * (Decimal("1") + self.DEAD_ZONE)
        lower = slow_ma * (Decimal("1") - self.DEAD_ZONE)

        detail = {
            "fast_ma": str(fast_ma),
            "slow_ma": str(slow_ma),
            "short_n": short_n,
            "long_n": long_n,
        }

        if fast_ma > upper:
            if has_position:
                return Signal(SIGNAL_HOLD, "趋势向上，但已有持仓，继续持有", detail=detail)
            return Signal(
                SIGNAL_BUY,
                f"快均线 {fast_ma} 上穿慢均线 {slow_ma}，趋势启动，买入",
                target_pct=self._position_pct(),
                detail=detail,
            )

        if fast_ma < lower:
            if not has_position:
                return Signal(SIGNAL_HOLD, "趋势向下，但没有持仓，观望", detail=detail)
            return Signal(
                SIGNAL_SELL,
                f"快均线 {fast_ma} 下穿慢均线 {slow_ma}，趋势走弱，全部平仓",
                detail=detail,
            )

        return Signal(SIGNAL_HOLD, "两条均线距离过近，趋势不明，等待", detail=detail)


# ===========================================================================
# T2 · 布林带（bollinger）
# ===========================================================================
class BollingerStrategy(StrategyBase):
    """T2 · 布林带均值回归。

    规则（需求原文）：
      mid = 均值, std = 标准差
      upper = mid + vol_tolerance × std
      lower = mid − vol_tolerance × std
      当前价 ≤ lower 且无仓 → buy
      当前价 ≥ upper 且有仓 → sell（全平）
      否则 → hold

    ★★ 这是**反向**策略：跌破下轨买、冲过上轨卖。
      它和 T1 的行为恰好相反 —— 单边行情里 T1 赚钱、T2 会过早抄底。
      这也正是产品文案里那句「遇到单边暴跌，我会过早抄底，你最好手动接管」的技术来源。
      （文案不是营销话术，而是这个公式的真实弱点。）
    """

    code: ClassVar[str] = "bollinger"
    name: ClassVar[str] = "AI 波动套利引擎"
    param_keys: ClassVar[tuple[str, ...]] = (
        "lookback_window",
        "vol_tolerance",
        "position_pct",
    )

    def required_candles(self) -> int:
        return int(self.params["lookback_window"])

    def compute(
        self,
        candles: Sequence[Mapping[str, Any]],
        current_price: Any,
        *,
        has_position: bool = False,
    ) -> Signal:
        closes = _closes(candles)
        need = self.required_candles()
        if len(closes) < need:
            return self._insufficient(need, len(closes))

        window = closes[-int(self.params["lookback_window"]):]
        mid = _mean(window)
        std = _stdev(window)
        tol = self.params["vol_tolerance"]
        upper = _quantize(mid + tol * std)
        lower = _quantize(mid - tol * std)
        price = _to_decimal(current_price)

        detail = {
            "mid": str(mid),
            "std": str(std),
            "upper": str(upper),
            "lower": str(lower),
            "price": str(price),
        }

        # ★★ std == 0 时必须 hold（这是一个真实的边界缺陷，测出来的）：
        #   窗口内价格完全不动时，上轨 = 下轨 = 中轨 = 均价，
        #   于是 `price <= lower` 与 `price >= upper` **同时成立**。
        #   后果：策略会在每一个完全横盘的窗口里无条件买入（且永远不“突破上轨”），
        #   因为价格只要等于均价就满足 `<= lower`。
        #   语义上“布林带套利”靠的是**偏离**；没有波动 = 没有偏离 = 不该出手。
        if std <= 0:
            return Signal(
                SIGNAL_HOLD,
                "窗口内价格完全无波动，布林带宽度为 0，没有偏离可套，等待",
                detail=detail,
            )

        if price <= lower:
            if has_position:
                return Signal(SIGNAL_HOLD, "价格仍在偏低区，但已有持仓，继续持有", detail=detail)
            return Signal(
                SIGNAL_BUY,
                f"价格 {price} 跌破下轨 {lower}，偏离均值，反向买入",
                target_pct=self._position_pct(),
                detail=detail,
            )

        if price >= upper:
            if not has_position:
                return Signal(SIGNAL_HOLD, "价格冲高但无持仓，观望（不追高）", detail=detail)
            return Signal(
                SIGNAL_SELL,
                f"价格 {price} 突破上轨 {upper}，回归均值，全部平仓",
                detail=detail,
            )

        return Signal(SIGNAL_HOLD, "价格在带内运行，等待偏离", detail=detail)


# ===========================================================================
# T3 · 多因子（multi_factor）
# ===========================================================================
class MultiFactorStrategy(StrategyBase):
    """T3 · 多因子融合。

    规则（需求原文）：
      趋势分 = fast_ma(5) / slow_ma(20) − 1，归一化到 [−1, 1]
      动量分 = 最近 5 根涨跌幅，归一化到 [−1, 1]
      波动率 = 最近 5 根收盘价标准差 / 均值
      综合分 = trend_weight × 趋势分 + momentum_weight × 动量分
      波动率 > vol_threshold 且无仓 → hold（回避）
      |综合分| > 0.2 → buy / sell
      否则 hold

    ★★ 「归一化到 [−1, 1]」的具体做法（需求未给公式，这里必须定一个）：
      用 `clamp(raw / 0.02, -1, 1)` —— 即**偏离 2% 视为满分信号**。
      为什么是 2%：本项目 tick 间隔 500ms、事件会把均分推动百分之几，
      2% 是一个“确实算得上明显”的幅度；用 1% 会让分数常年顶在天花板（失去区分度），
      用 5% 则极少触及（策略几乎永远 hold）。
      ⚠️ 这是一个**子类实现选择**，不是需求给定的常数 —— 已在交付说明里如实报告。
    """

    code: ClassVar[str] = "multi_factor"
    name: ClassVar[str] = "AI 多因子融合引擎"
    param_keys: ClassVar[tuple[str, ...]] = (
        "trend_weight",
        "momentum_weight",
        "vol_threshold",
        "position_pct",
    )

    #: 固定使用 60 根 1 分钟 K 线（需求原文）
    LOOKBACK: ClassVar[int] = 60
    #: 趋势/动量的归一化基准：偏离 2% = 满分
    NORM_BASE: ClassVar[Decimal] = Decimal("0.02")
    #: 出手阈值（需求原文 0.2）
    ENTRY_THRESHOLD: ClassVar[Decimal] = Decimal("0.2")

    @classmethod
    def validate_params(cls, params: Mapping[str, Any]) -> None:
        super().validate_params(params)
        trend_w = _coerce_param("trend_weight", params.get("trend_weight"))
        mom_w = _coerce_param("momentum_weight", params.get("momentum_weight"))
        # ★ 两个权重之和不为 0：否则综合分恒为 0，策略永远 hold ——
        #   而且不报任何错。玩家会以为是行情的问题，反复调参也没用。
        if trend_w + mom_w <= 0:
            raise StrategyParamError(
                "趋势权重与动量权重不能同时为 0（否则综合分恒为 0，策略永不动作）"
            )

    def required_candles(self) -> int:
        return self.LOOKBACK

    def _normalize(self, raw: Decimal) -> Decimal:
        """把比值归一化到 [−1, 1]（见类文档里关于 2% 的说明）。"""
        return _clamp(raw / self.NORM_BASE, Decimal("-1"), Decimal("1"))

    def compute(
        self,
        candles: Sequence[Mapping[str, Any]],
        current_price: Any,
        *,
        has_position: bool = False,
    ) -> Signal:
        closes = _closes(candles)
        need = self.required_candles()
        if len(closes) < need:
            return self._insufficient(need, len(closes))

        window = closes[-self.LOOKBACK:]
        fast_ma = _mean(window[-5:])
        slow_ma = _mean(window[-20:])

        # ---- 趋势分：快慢均线的相对偏离 ----
        trend_raw = (fast_ma / slow_ma - Decimal("1")) if slow_ma != 0 else _ZERO
        trend_score = self._normalize(trend_raw)

        # ---- 动量分：最近 5 根的涨跌幅 ----
        base_price = window[-5]
        momentum_raw = ((window[-1] / base_price - Decimal("1")) if base_price != 0 else _ZERO)
        momentum_score = self._normalize(momentum_raw)

        # ---- 波动率：最近 5 根收盘价的标准差 / 均值 ----
        recent5 = window[-5:]
        avg5 = _mean(recent5)
        volatility = _quantize(_stdev(recent5) / avg5) if avg5 != 0 else _ZERO

        # ---- 综合分 ----
        score = _quantize(
            self.params["trend_weight"] * trend_score
            + self.params["momentum_weight"] * momentum_score
        )

        detail = {
            "trend_score": str(trend_score),
            "momentum_score": str(momentum_score),
            "volatility": str(volatility),
            "score": str(score),
            "vol_threshold": str(self.params["vol_threshold"]),
        }

        # ---- 波动过滤（只在**开新仓**时生效）----
        # ★ 为什么平仓不受波动过滤约束：
        #   波动大恰恰是最该跑的时候。若连平仓也要求“波动小”，
        #   策略会在最危险的时刻被自己的过滤器锁在仓位里 ——
        #   而文案里承诺的是「三个维度意见一致才出手」，那是关于「出手」的。
        if not has_position and volatility > self.params["vol_threshold"]:
            return Signal(
                SIGNAL_HOLD,
                f"波动率 {volatility} 超过阈值 {self.params['vol_threshold']}，回避",
                detail=detail,
            )

        if score > self.ENTRY_THRESHOLD:
            if has_position:
                return Signal(SIGNAL_HOLD, f"多因子共振（{score}），继续持有", detail=detail)
            return Signal(
                SIGNAL_BUY,
                f"多因子共振（综合分 {score}），趋势与动量同向，买入",
                target_pct=self._position_pct(),
                detail=detail,
            )

        if score < -self.ENTRY_THRESHOLD:
            if not has_position:
                return Signal(SIGNAL_HOLD, f"多因子转弱（{score}），但无持仓，观望", detail=detail)
            return Signal(
                SIGNAL_SELL,
                f"多因子共振转弱（综合分 {score}），全部平仓",
                detail=detail,
            )

        return Signal(SIGNAL_HOLD, f"多因子意见分歧（综合分 {score}），等待确认", detail=detail)


# ===========================================================================
# 注册表
# ===========================================================================
#: 代码 -> 策略类。
#: ★ 顺序即前端展示顺序（T1 → T2 → T3）。dict 在 3.7+ 保序，这里依赖这个特性。
STRATEGIES: Dict[str, type[StrategyBase]] = {
    DualMAStrategy.code: DualMAStrategy,
    BollingerStrategy.code: BollingerStrategy,
    MultiFactorStrategy.code: MultiFactorStrategy,
}

STRATEGY_CODES: tuple[str, ...] = tuple(STRATEGIES.keys())

#: 代码 -> 元信息（价格 / 单次算力 —— 需求已拍板，不要改）。
#:
#: ★ 价格与算力写在这里而不是配置表：
#:   它们是**产品定价**（跟玩法平衡强相关），改动必然伴随文案与文档改动；
#:   放进环境变量只会让“线上和文档不一致”变成可能，而没有任何好处。
STRATEGY_META: Dict[str, Dict[str, Any]] = {
    DualMAStrategy.code: {
        "code": DualMAStrategy.code,
        "name": DualMAStrategy.name,
        "tier": "T1",
        "unlock_cost": Decimal("0"),
        "cost_per_call": Decimal("1"),
        "tagline": "最适合入门的趋势跟随",
        "self_statement": (
            "我擅长在趋势启动时跟进。但如果你在横盘里用我，"
            "我会频繁误判——别怪我，是你的行情太无聊。"
        ),
    },
    BollingerStrategy.code: {
        "code": BollingerStrategy.code,
        "name": BollingerStrategy.name,
        "tier": "T2",
        "unlock_cost": Decimal("1000"),
        "cost_per_call": Decimal("3"),
        "tagline": "震荡行情里做均值回归",
        "self_statement": (
            "我擅长在价格偏离均值时反向布局。但如果遇到单边暴跌，"
            "我会过早抄底——那时候，你最好手动接管。"
        ),
    },
    MultiFactorStrategy.code: {
        "code": MultiFactorStrategy.code,
        "name": MultiFactorStrategy.name,
        "tier": "T3",
        "unlock_cost": Decimal("5000"),
        "cost_per_call": Decimal("10"),
        "tagline": "三维共振，出手更少但更稳",
        "self_statement": (
            "我同时看三个维度，只在它们意见一致时才出手。"
            "所以我出手少、错得少。但我的参数需要你耐心调——"
            "调不好，我等于不存在。"
        ),
    },
}


def get_strategy_class(code: str) -> type[StrategyBase]:
    """按代码取策略类。

    :raises KeyError: 代码不存在（调用方应转成 STRATEGY_NOT_FOUND）
    """
    return STRATEGIES[code]


def get_strategy_meta(code: str) -> Dict[str, Any]:
    """按代码取元信息。

    :raises KeyError: 代码不存在
    """
    return STRATEGY_META[code]


def validate_params(code: str, params: Mapping[str, Any]) -> Dict[str, Any]:
    """对外统一的参数校验入口：校验并返回**补齐默认值后**的参数字典。

    :raises KeyError:             策略代码不存在
    :raises StrategyParamError:   参数不合法

    ★ 返回补齐后的字典（而不是只做校验）：
      API 层需要把它原样存进 strategies.params。若校验完还让调用方自己填默认值，
      两处逻辑迟早会漂 —— 而漂了之后「库里存的参数」与「引擎实际用的参数」就不是一回事，
      这类 bug 极难发现（界面上显示 50%，引擎按默认 50 跑，看起来完全正常）。
    """
    cls = get_strategy_class(code)
    instance = cls(params)
    # 用实例化后的 Decimal 值回写：存进 JSONB 时序列化成数字字符串更稳，
    # 但这里转回 float 会丢精度 —— 所以保留 Decimal，由调用方（schema）序列化。
    return {key: instance.params[key] for key in cls.param_keys}

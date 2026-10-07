# 文件路径: backend/app/services/engine/base.py
# 用途: 价格引擎抽象基类 + 三种模式共用的工具函数与状态快照。
#
# 设计说明（设计文档 7.1 基础类）
# ------------------------------------------------------------------
# 三种模式（A 随机 / B 半自动 / C 全手动）共用同一个接口：
#     tick()        —— 生成下一帧全部品种的价格
#     trigger_event() —— 施加一次事件冲击
# 差异只在于「价格怎么算」，因此把公共部分（状态、快照、价格保护、
# 冲击施加）全部收在基类，子类只实现 tick / trigger_event。
#
# 【关于 Decimal】
# 引擎内部全程使用 Decimal，绝不用 float 存价格。
# 唯一允许出现 float 的地方是 math/random 的采样结果（如 random.gauss），
# 且必须在第一时间用 Decimal(str(x)) 转换 —— 直接 Decimal(float) 会把
# 浮点的二进制误差原样带进来（例如 Decimal(0.1) = 0.1000000000000000055511...）。

from __future__ import annotations

import time
from abc import ABC, abstractmethod
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any, Dict, Iterable, List, Mapping, Optional

from app.services.engine.symbols import SYMBOLS, get_all_symbols, get_initial

__all__ = [
    "PriceEngine",
    "PriceMap",
    "now_ms",
    "quantize_price",
    "clamp_price",
    "to_decimal",
    "PRICE_QUANT",
    "MIN_PRICE",
    "MAX_PRICE",
]

# ===========================================================================
# 价格精度与安全边界
# ===========================================================================
# 价格保留 4 位小数，与数据库 orders.price / trades.price 的 Numeric(18,4) 对齐，
# 避免「引擎里有 8 位小数、入库被截断、对账对不上」这类问题。
PRICE_QUANT: Decimal = Decimal("0.0001")

# ⚠️ 安全下限：价格绝不允许 ≤ 0。
#    原因：Mode A 用的是**加法**随机游走（price += delta），
#    理论上连续下跌可以把价格推到 0 甚至负数；
#    而价格一旦为负，持仓盈亏、手续费、保证金、均分/10 的换算全部失去意义。
#    这个下限是防御性设计，设计文档未规定，故取一个「比最小初始价 4.10 小 4 个数量级」
#    的值，正常行情永远不会触及。若需改为「归零即下市」，请告知。
MIN_PRICE: Decimal = Decimal("0.0001")

# 安全上限：防止插针输入错误（如把 8.5 输成 850000）把价格打到天上
MAX_PRICE: Decimal = Decimal("1000000")

# 类型别名：品种代码 → 价格
PriceMap = Dict[str, Decimal]


# ===========================================================================
# 工具函数
# ===========================================================================
def now_ms() -> int:
    """当前 epoch 毫秒时间戳。

    与 models/ticks.ts、models/news.ts、models/channel_events.ts 的 BIGINT 毫秒
    保持同一口径 —— 全系统时间只有这一种表示，不做时区转换。

    说明：脚手架里预留了 app/utils/time.py，等它落地后可改为从那里导入，
    目前为了让引擎模块自包含、可独立单测，先在本文件内实现。
    """
    return int(time.time() * 1000)


def to_decimal(value: Any) -> Decimal:
    """把任意数值安全地转成 Decimal。

    关键点：float 必须经 str() 中转。
        Decimal(0.1)      → 0.1000000000000000055511151231257827021181583404541015625
        Decimal(str(0.1)) → 0.1
    这是全引擎唯一允许接触 float 的入口，所以安全转换集中在这里做。
    """
    if isinstance(value, Decimal):
        return value
    if isinstance(value, float):
        return Decimal(str(value))
    if isinstance(value, int):
        return Decimal(value)
    if isinstance(value, str):
        try:
            return Decimal(value)
        except InvalidOperation as exc:  # pragma: no cover - 仅防御非法输入
            raise ValueError(f"无法转换为 Decimal: {value!r}") from exc
    raise TypeError(f"不支持的类型 {type(value).__name__}: {value!r}")


def quantize_price(price: Decimal) -> Decimal:
    """把价格取整到 4 位小数（四舍五入），与 Numeric(18,4) 对齐。"""
    return price.quantize(PRICE_QUANT, rounding=ROUND_HALF_UP)


def clamp_price(price: Decimal) -> Decimal:
    """把价格限制在 [MIN_PRICE, MAX_PRICE] 合法区间内。

    见 MIN_PRICE 的注释：Mode A 的加法游走在极端情况下可能产生非正价格，
    这里统一兜底，保证任何时刻对外暴露的价格都是可交易的。
    """
    if price < MIN_PRICE:
        return MIN_PRICE
    if price > MAX_PRICE:
        return MAX_PRICE
    return price


# ===========================================================================
# 抽象基类
# ===========================================================================
class PriceEngine(ABC):
    """价格引擎抽象基类。

    子类必须实现：
        tick()                                   —— 推进一步，返回全部品种的最新价
        trigger_event(event_type, symbols, ...)  —— 施加事件冲击

    基类提供：
        prices                     —— 当前价格表（子类直接读写这个属性）
        get_price / snapshot       —— 读价
        load_state                 —— 从快照恢复（进程重启 / 频道重载）
        _apply_impact              —— 统一的乘数冲击施加（A/B/C 共用）
        tick_index / last_event_* —— 供广播与事件标签使用的元信息
    """

    #: 模式标识，子类覆盖为 "A" / "B" / "C"，用于写入 ticks.mode
    mode: str = "?"

    def __init__(self) -> None:
        # 初始价格表：每个品种从 get_initial() 起算
        self.prices: PriceMap = {symbol: get_initial(symbol) for symbol in get_all_symbols()}

        # tick 计数器：从 0 开始，每次 tick() 调用 +1。
        # 用于前端断线重连后判断「我落后了多少帧」，以及日志排查。
        self.tick_index: int = 0

        # 最近一次事件信息，供 ticks.event_tag 与新闻生成使用
        self.last_event_type: Optional[str] = None
        self.last_event_symbols: List[str] = []
        self.last_event_magnitudes: Dict[str, Decimal] = {}
        self.last_event_tag: Optional[str] = None

        # 最近一次多空方向（+1 涨 / -1 跌），仅 Mode A 事件会用到，
        # 供 news.generate_news 生成「利好/利空」方向的新闻。
        self.last_event_directions: Dict[str, int] = {}

    # -----------------------------------------------------------------------
    # 抽象接口
    # -----------------------------------------------------------------------
    @abstractmethod
    def tick(self) -> PriceMap:
        """推进一个 tick（设计文档 5.2：每 500ms 调用一次）。

        :return: 品种代码 → 最新价格 的完整映射（包含全部 11 个品种）
        """
        raise NotImplementedError

    @abstractmethod
    def trigger_event(
        self,
        event_type: str,
        symbols: Optional[Iterable[str]] = None,
        magnitude: Optional[float] = None,
    ) -> PriceMap:
        """施加一次事件冲击。

        :param event_type: quiz / monthly / final / adaptive / black_swan
        :param symbols:    受影响品种；None 表示全部品种
        :param magnitude:  幅度（百分比小数，0.0075 = 0.75%）；
                           Mode A/B 传 None 时按已确认的概率分布随机抽取，
                           Mode C 由导演直接指定。
        :return: 冲击后的完整价格表
        """
        raise NotImplementedError

    # -----------------------------------------------------------------------
    # 读价
    # -----------------------------------------------------------------------
    def get_price(self, symbol: str) -> Decimal:
        """取单个品种的当前价格。

        :raises KeyError: 品种代码不存在
        """
        return self.prices[symbol]

    def snapshot(self) -> PriceMap:
        """返回当前价格表的浅拷贝。

        ⚠️ 一定要拷贝：调用方（广播任务、API 响应）拿到的是快照，
        不能让它持有引擎内部对象，否则下一次 tick 会「透过历史数据看到未来」。
        """
        return dict(self.prices)

    def snapshot_as_float(self) -> Dict[str, float]:
        """价格表的 float 版本，专供 JSON/WebSocket 序列化。

        JSON 没有 Decimal 类型，广播时统一转 float 输出；
        Decimal 仍作为系统内部与数据库的唯一口径。
        """
        return {symbol: float(price) for symbol, price in self.prices.items()}

    # -----------------------------------------------------------------------
    # 状态恢复
    # -----------------------------------------------------------------------
    def load_state(self, prices: Mapping[str, Any], tick_index: Optional[int] = None) -> None:
        """从快照恢复价格（进程重启 / 频道重新载入时使用）。

        - 只接受已知品种，未知代码直接忽略（防止脏数据污染引擎）
        - 恢复后依然过一遍 clamp_price，保证区间合法
        """
        for symbol, value in prices.items():
            if symbol in SYMBOLS:
                self.prices[symbol] = clamp_price(to_decimal(value))
        if tick_index is not None:
            self.tick_index = int(tick_index)

    def reset(self) -> PriceMap:
        """把全部品种恢复为初始价格（账号/频道重置用）。"""
        self.prices = {symbol: get_initial(symbol) for symbol in get_all_symbols()}
        self.tick_index = 0
        self.last_event_type = None
        self.last_event_symbols = []
        self.last_event_magnitudes = {}
        self.last_event_tag = None
        self.last_event_directions = {}
        return self.snapshot()

    # -----------------------------------------------------------------------
    # 公共冲击施加逻辑（A/B/C 三种模式的 trigger_event 都走这里）
    # -----------------------------------------------------------------------
    def _apply_impact(self, impacts: Mapping[str, Decimal], event_tag: Optional[str] = None) -> PriceMap:
        """按「乘数」施加价格冲击，并记录事件元信息。

        :param impacts:   品种代码 → 乘数（0.97 表示跌 3%，1.03 表示涨 3%）
        :param event_tag: 写入 ticks.event_tag 的事件标签（通常就是 event_type）

        为什么用乘数而不是加减法：
        设计文档 5.3 的幅度全部是「百分比」（如 5%~10%），
        百分比天然对应乘数 1±pct，且乘数不会把正价格打成负数。
        """
        for symbol, multiplier in impacts.items():
            if symbol not in self.prices:
                continue
            new_price = self.prices[symbol] * multiplier
            self.prices[symbol] = quantize_price(clamp_price(new_price))

        self.last_event_symbols = list(impacts.keys())
        self.last_event_magnitudes = {
            symbol: abs(multiplier - Decimal("1")) for symbol, multiplier in impacts.items()
        }
        self.last_event_tag = event_tag
        return self.snapshot()

    @staticmethod
    def _resolve_symbols(symbols: Optional[Iterable[str]]) -> List[str]:
        """把 symbols 参数规范化为「有效品种代码列表」。

        None → 全部品种；未知名代码 → 过滤掉（不抛异常，避免一个手误导致整条广播失败）。
        """
        if symbols is None:
            return get_all_symbols()
        return [symbol for symbol in symbols if symbol in SYMBOLS]

    def __repr__(self) -> str:  # pragma: no cover - 仅调试用
        head = ", ".join(f"{s}={self.prices[s]}" for s in list(self.prices)[:3])
        return f"<{self.__class__.__name__} mode={self.mode} tick={self.tick_index} {head} ...>"

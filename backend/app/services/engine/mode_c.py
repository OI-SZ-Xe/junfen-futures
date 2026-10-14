# 文件路径: backend/app/services/engine/mode_c.py
# 用途: Mode C 全手动引擎 —— 价格完全由导演决定，系统不生成任何随机波动。
#
# 设计说明（设计文档 5.6 Mode C 手动控制 / 7.5 Mode C 引擎）
# ------------------------------------------------------------------
# tick() 不做任何计算，只把当前价格原样返回。
# 也就是说：Mode C 下 tick 的唯一作用是「心跳 + 广播」，
# 价格只有在导演 set_price / trigger_event 之后才会变。
#
# 与文档的两点差异（都是必要修正，已注释说明）：
#   1) 文档 7.5 的 trigger_event 是 `price *= (1 + magnitude)`，方向由 magnitude 的
#      正负号承载（导演输入 -0.05 表示跌 5%）。本实现照此，**不做**随机取方向。
#   2) 文档未给 set_price 的价格合法性校验，本实现补上「必须为正」检查 ——
#      否则导演一次手误输入负数，会把全场玩家的持仓盈亏算成天文数字。

from __future__ import annotations

from decimal import Decimal
from typing import Dict, Iterable, Mapping, Optional

from app.services.engine.base import (
    MAX_PRICE,
    PriceEngine,
    PriceMap,
    clamp_price,
    quantize_price,
    to_decimal,
)
from app.services.engine.events import EVENT_TYPES
from app.services.engine.symbols import SYMBOLS

__all__ = ["ModeCEngine"]


class ModeCEngine(PriceEngine):
    """Mode C：导演全手动控制价格。

    :param channel_id: 所属频道 ID。仅作标识与日志用途，引擎本身不访问数据库。
    """

    mode = "C"

    def __init__(self, channel_id: Optional[int] = None) -> None:
        super().__init__()
        self.channel_id = channel_id

        # 导演改价历史：仅保留最近若干条，用于前端展示「刚刚谁改了哪一笔」。
        # 只存内存，不落库 —— 持久化的操作日志由 models/director_logs 承担。
        self._price_changes: list[Dict[str, object]] = []

    # -----------------------------------------------------------------------
    # tick：不产生任何变化
    # -----------------------------------------------------------------------
    def tick(self) -> PriceMap:
        """Mode C 不自动变化，只有导演改价才变（设计文档 7.5）。

        仍会递增 tick_index：广播任务需要 tick 号来做丢帧检测与心跳。

        ★★ 【分数上限保护（2026-10-13）】唯一会变的是**分数**：
          `self._apply_score_regression()` 会把超限的均分/总分温和拉回。
          ⚠️ 它**不会**碰价格 —— Mode C 的价格完全由导演控制
             （已拍板规则 A216：导演改价/插针只改价格、不改分数；反之亦然）。
             因此导演可能看到“均分在回落，但价格没动”——这是**正确**的，
             要同步价格请用「事件」（它会同时改分数与价格）。
        """
        self._apply_score_regression()
        self.tick_index += 1
        return self.snapshot()

    # -----------------------------------------------------------------------
    # 导演改价
    # -----------------------------------------------------------------------
    def set_price(self, symbol: str, value: Decimal | float | int | str) -> PriceMap:
        """设置单个品种的价格（设计文档 7.5 / 13.2 价格控制）。

        :param symbol: 品种代码
        :param value:  新价格，必须为正
        :raises KeyError:   品种代码不存在
        :raises ValueError: 价格非正或超出上限
        """
        if symbol not in SYMBOLS:
            raise KeyError(f"未知品种 {symbol!r}")

        price = quantize_price(to_decimal(value))
        if price <= 0:
            raise ValueError(f"{symbol} 价格必须为正，收到 {price}")
        if price > MAX_PRICE:
            raise ValueError(f"{symbol} 价格超出上限 {MAX_PRICE}，收到 {price}")

        old_price = self.prices[symbol]
        self.prices[symbol] = clamp_price(price)
        self._record_change(symbol, old_price, self.prices[symbol], "set_price")
        return self.snapshot()

    def set_prices(self, prices: Mapping[str, Decimal | float | int | str]) -> PriceMap:
        """批量设置多个品种的价格（导演一次调整一整行）。

        未知品种被忽略而非报错：前端可能带着已下架品种一起提交，
        整批失败会让导演很烦躁。
        """
        for symbol, value in prices.items():
            if symbol not in SYMBOLS:
                continue
            new_price = quantize_price(to_decimal(value))
            if new_price <= 0 or new_price > MAX_PRICE:
                continue
            old_price = self.prices[symbol]
            self.prices[symbol] = clamp_price(new_price)
            self._record_change(symbol, old_price, self.prices[symbol], "set_prices")
        return self.snapshot()

    def adjust_price(self, symbol: str, delta_pct: float) -> PriceMap:
        """按百分比微调价格（前端滑块的「＋1% / －1%」按钮）。

        :param delta_pct: 百分比小数，如 0.01 = 上调 1%，-0.01 = 下调 1%
                          必须 > -1（-1 表示归零，归零意味着下市，不做静默处理）

        :raises ValueError: delta_pct ≤ -1（会把价格打到 0 或负数）
        """
        if symbol not in SYMBOLS:
            raise KeyError(f"未知品种 {symbol!r}")

        delta = to_decimal(delta_pct)
        if delta <= Decimal("-1"):
            # 与 set_price 保持一致：非正价格一律明确拒绝，而不是静默夹到地板价
            # （静默夹取会让导演误以为「我设成 0 了」，实际得到 0.0001）
            raise ValueError(f"调整幅度 {delta_pct} 会使价格非正，已拒绝")

        old_price = self.prices[symbol]
        new_price = old_price * (Decimal("1") + delta)
        self.prices[symbol] = quantize_price(clamp_price(new_price))
        self._record_change(symbol, old_price, self.prices[symbol], "adjust_price")
        return self.snapshot()

    # -----------------------------------------------------------------------
    # 事件冲击
    # -----------------------------------------------------------------------
    def trigger_event(
        self,
        event_type: str,
        symbols: Optional[Iterable[str]] = None,
        magnitude: Optional[float] = None,
    ) -> PriceMap:
        """导演手动触发事件（设计文档 7.5 / 13.3 事件触发区）。

        :param event_type: quiz / monthly / final / adaptive / black_swan
        :param symbols:    受影响品种；None = 全部
        :param magnitude:  **方向即正负**：0.03 = 涨 3%，-0.05 = 跌 5%。
                           传 None 时视为 0（即价格不变）——Mode C 没有「随机幅度」这个概念，
                           幅度必须由导演给出。
        :return: 冲击后的价格表
        """
        if event_type not in EVENT_TYPES:
            raise ValueError(f"未知事件类型 {event_type!r}")

        target_symbols = self._resolve_symbols(symbols)
        m = 0.0 if magnitude is None else magnitude

        impacts: Dict[str, Decimal] = {}
        directions: Dict[str, int] = {}
        for symbol in target_symbols:
            multiplier = Decimal("1") + Decimal(str(m))
            if multiplier <= 0:
                # 导演输入 -1 或更低会得出非正价格，直接拒绝而不是静默修正
                raise ValueError(f"幅度 {m} 会导致 {symbol} 价格非正，已拒绝")
            impacts[symbol] = multiplier
            directions[symbol] = 1 if m >= 0 else -1

        self.last_event_directions = directions

        # ★★ 【分数系统改造】分数（均分/总分）与价格用**同一个乘数**（同向，Q2）
        #   Mode C 的价格仍完全由导演控制（本轮不改价格规则），
        #   但分数要跟着导演给出的方向/幅度同步变化。
        #   ⚠️ **只对事件生效**：导演的 set_price / adjust_price / manual_pin
        #      属于“市场操作”，**不会**改分数 —— 见文件头说明。
        self._apply_quantity_impact(impacts, rng=self._score_rng)

        result = self._apply_impact(impacts, event_tag=event_type)
        self.last_event_type = event_type

        # 记录到改价历史（体现为「事件」而非「改价」）
        for symbol, multiplier in impacts.items():
            self._record_change(symbol, self.prices[symbol] / multiplier, self.prices[symbol], event_type)

        return result

    # -----------------------------------------------------------------------
    # 辅助
    # -----------------------------------------------------------------------
    def reset_prices(self) -> PriceMap:
        """把价格重置为初始值（导演「重新开始」）。"""
        self._price_changes.clear()
        return self.reset()

    def recent_changes(self, limit: int = 20) -> list[Dict[str, object]]:
        """返回最近若干条改价记录（最新的在前）。"""
        return list(reversed(self._price_changes[-limit:]))

    def _record_change(self, symbol: str, old_price: Decimal, new_price: Decimal, action: str) -> None:
        """记录一条内存改价日志，容量上限 200 条防止长期运行内存膨胀。"""
        self._price_changes.append(
            {
                "symbol": symbol,
                "name": SYMBOLS[symbol]["name"],
                "old_price": old_price,
                "new_price": new_price,
                "action": action,
                "tick": self.tick_index,
            }
        )
        if len(self._price_changes) > 200:
            del self._price_changes[:100]

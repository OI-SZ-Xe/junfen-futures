# 文件路径: backend/app/services/engine/mode_a.py
# 用途: Mode A 纯随机引擎 —— 开放式沙盒，不需要导演，价格完全由随机过程驱动。
#
# 设计说明（设计文档 5.2 tick 生成 / 5.3 事件触发 / 7.3 Mode A 引擎）
# ------------------------------------------------------------------
# 每个 tick 对每个品种做两步：
#   1) 随机游走：delta ~ N(0, price × sigma)，price += delta
#      （sigma 是收益率标准差：各科 0.0005、体育 0.0001、素养班 0.0002、
#        平行班 0.0005、差班 0.001）
#   2) 弱均值回归：price += 0.02 × (初始价 − price)
#      回归目标是**初始价**，不是移动均线 —— 照设计文档 7.3 的 base = get_initial()。
#      作用：防止长跑几百小时后价格漂移到离谱的位置。
#
# 事件冲击：
#   方向随机（±1），幅度按 events.MAGNITUDE_BANDS 的概率分布抽取。
#
# 与设计文档的一处差异（已确认无碍）：
#   文档 7.3 把 _random_magnitude 写在 ModeAEngine 内部，7.4 的 Mode B 注释写「同 Mode A」。
#   为避免同一套分布在两处各写一遍、日后改歪，本实现把分布提到 events.py，
#   Mode A / B 共同引用 events.random_magnitude()。数值逐条照抄，未做改动。

from __future__ import annotations

import random
from decimal import Decimal
from typing import Dict, Iterable, Optional

from app.services.engine.base import (
    PriceEngine,
    PriceMap,
    clamp_price,
    quantize_price,
    to_decimal,
)
from app.services.engine.events import EVENT_TYPES, random_magnitude
from app.services.engine.symbols import get_all_symbols, get_initial, get_sigma

__all__ = ["ModeAEngine", "MEAN_REVERSION_STRENGTH", "SIGMA_BASE"]

# 弱均值回归强度（设计文档 5.2 / 7.3：回归强度是 0.02）
MEAN_REVERSION_STRENGTH: Decimal = Decimal("0.02")

# 基准标准差倍率。文档 7.3 直接用 get_sigma(symbol)，
# 这里保留一个可调倍率（默认 1.0），方便做「行情更疯狂/更平淡」的实验，
# 不影响默认行为。
SIGMA_BASE: Decimal = Decimal("1.0")


class ModeAEngine(PriceEngine):
    """Mode A：纯随机模拟器。

    无状态依赖 —— 不需要频道、不需要导演、不需要 Redis，
    因此可以直接被单测实例化：`eng = ModeAEngine(); eng.tick()`。
    """

    mode = "A"

    def __init__(self, seed: Optional[int] = None) -> None:
        """
        :param seed: 随机种子。传入则结果完全可复现（写测试、debug 复现问题用）；
                     默认 None 表示使用系统熵源。
        """
        super().__init__()
        # 使用独立的 random.Random 实例，而不是全局 random 模块：
        # 避免与其他模块（如成就系统抽奖）互相干扰随机序列，
        # 也让「同种子同结果」的保证真正成立。
        self._rng = random.Random(seed)

    # -----------------------------------------------------------------------
    # tick：随机游走 + 弱均值回归
    # -----------------------------------------------------------------------
    def tick(self) -> PriceMap:
        """推进一个 tick，返回全部品种的最新价格。"""
        for symbol in get_all_symbols():
            price = self.prices[symbol]

            # ---- 第 1 步：随机游走 ----
            # sigma 是收益率标准差，故实际波动幅度 = price × sigma
            sigma = get_sigma(symbol) * SIGMA_BASE
            # 理论上的价格标准差。用 float 采样再转 Decimal 是必须的：
            # random.gauss 只接受 float，而 Decimal 没有正态分布采样器。
            std = float(price * sigma)
            delta = to_decimal(self._rng.gauss(0.0, std))
            price = price + delta

            # ---- 第 2 步：弱均值回归 ----
            # 往初始价拉 2%。注意顺序：文档先加随机、再回归，此处保持一致。
            base = get_initial(symbol)
            price = price + MEAN_REVERSION_STRENGTH * (base - price)

            # ---- 边界保护 + 精度对齐 ----
            # clamp_price 兜住「加法游走可能把价格打到 ≤0」的极端情况（见 base.py 说明）
            self.prices[symbol] = quantize_price(clamp_price(price))

        self.tick_index += 1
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
        """施加事件冲击（设计文档 7.3）。

        :param event_type: quiz / monthly / final / adaptive / black_swan
        :param symbols:    受影响品种；None = 全部
        :param magnitude:  指定幅度（如导演手动干预）；None = 按概率分布随机抽取
        :return: 冲击后的价格表

        方向：文档为 `direction = random.choice([-1, 1])`，即每个品种独立随机取正负。
        这符合「考试可能超常发挥也可能翻车」的设定。
        """
        if event_type not in EVENT_TYPES:
            raise ValueError(f"未知事件类型 {event_type!r}")

        target_symbols = self._resolve_symbols(symbols)
        impacts: Dict[str, Decimal] = {}
        directions: Dict[str, int] = {}

        for symbol in target_symbols:
            # 幅度：未指定则按分布抽样；指定则取绝对值（方向仍随机，保持与文档一致）
            m = abs(magnitude) if magnitude is not None else random_magnitude(event_type)

            # 方向随机
            direction = self._rng.choice([-1, 1])
            directions[symbol] = direction

            # 乘数 = 1 + 方向 × 幅度
            multiplier = Decimal("1") + Decimal(str(direction * m))
            # 理论上 multiplier 可能为负（若 magnitude > 1），clamp 兜底
            if multiplier <= 0:
                multiplier = Decimal("0.01")
            impacts[symbol] = multiplier

        # 先保存方向（_apply_impact 不会覆盖 directions），供新闻生成使用
        self.last_event_directions = directions
        # 施加冲击并记录事件元信息（供 ticks.event_tag / 广播使用）
        result = self._apply_impact(impacts, event_tag=event_type)
        self.last_event_type = event_type
        return result

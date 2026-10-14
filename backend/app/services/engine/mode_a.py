# 文件路径: backend/app/services/engine/mode_a.py
# 用途: Mode A 纯随机引擎 —— 开放式沙盒，不需要导演。
#
# ★★ 【分数系统改造（2026-10-12 拍板：方案 2a 锚定式）】
# ------------------------------------------------------------------
#   改造前：价格是**状态**（加法随机游走 + 向初始价均值回归），分数是常量。
#   改造后：**分数是状态**，价格由分数派生：
#
#     平时每一 tick：
#       锚点 = 当前均分 ÷ 10（科目）/ 初始价 × 当前总分÷初始总分（班级）
#       price = 锚点 × (1 + 噪声)        噪声 ~ N(0, sigma)
#     考试事件：
#       ① 先把分数乘上 (1 + 方向×幅度)   ← 均分/总分阶跃
#       ② 再把价格设到「新锚点 × (1 + 噪声)」← 价格跳到新分数附近
#
#   ⚠⚠ 三个必须知道的后果（都是**故意**的，不是缺陷）：
#     1) **价格不再有记忆**：每帧都从锚点重算，而不是在上一帧上累加。
#        因此「价格自由游走」的含义变成了「围绕分数的抖动」，
#        幅度由 sigma 决定（各科 0.05%）。这是“分数不动、价格微振”的代价。
#     2) **均值回归那一步自然消失了** —— 回归目标从「初始价」变成了
#        「当前锚点」，而重算本身就是 100% 回归。MEAN_REVERSION_STRENGTH
#        因此保留但**不再使用**（保留是为了不破坏外部导入与文档引用）。
#     3) 越界的兜底仍在：clamp_price 保证价格恒正且不超上限。
#
# 事件冲击：
#   方向随机（±1），幅度按 events.MAGNITUDE_BANDS 的概率分布抽取。
#   ★ 同向（Q2）：**分数与价格用同一个乘数**（见 base._apply_quantity_impact 说明），
#     因此不可能出现“分数跌、价格涨”这种自相矛盾。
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
from app.services.engine.symbols import get_all_symbols, get_sigma

__all__ = ["ModeAEngine", "MEAN_REVERSION_STRENGTH", "SIGMA_BASE"]

# ⚠️ 【已弃用但保留】改造前用 0.02 把价格往**初始价**拉。
#    锚定式下价格每帧都从锚点重算，回归是 100%，本常量不再参与任何计算。
#    保留它是因为：① 测试与文档仍引用这个名字；② 将来若要做“半锚定”（部分记忆），
#    它就是那个“向锚点回拉的强度”。
MEAN_REVERSION_STRENGTH: Decimal = Decimal("0.02")

# 基准标准差倍率（噪声幅度倍率）。文档 7.3 直接用 get_sigma(symbol)，
# 这里保留一个可调倍率（默认 1.0），方便做「行情更疯狂/更平淡」的实验。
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
    # tick：锚定式（price = 锚点 × (1 + 噪声)）
    # -----------------------------------------------------------------------
    def anchored_price(self, symbol: str) -> Decimal:
        """当前分数对应的「锚点价 × (1 + 噪声)」—— 本引擎价格规则的**唯一实现**。

        tick 与 trigger_event 都调它，保证两条路径的价格口径完全一致
        （否则“考试后的价格”与“考试后下一帧的价格”会用不同公式，
          表现为事件效果一闪而过）。

        :param symbol: 品种代码
        :return: 量化到 4 位小数、且已过 clamp 的价格
        """
        anchor = self.anchor_price(symbol)
        # sigma 是**收益率**标准差，因此直接用乘法噪声：price = anchor × (1 + z)
        # random.gauss 只接受 float，而 Decimal 没有正态分布采样器 ——
        # 因此这里采样 float 后立即经 to_decimal 转回（见 base.py 的 Decimal 约定）。
        sigma = float(get_sigma(symbol) * SIGMA_BASE)
        factor = to_decimal(1.0 + self._rng.gauss(0.0, sigma))
        return quantize_price(clamp_price(anchor * factor))

    def tick(self) -> PriceMap:
        """推进一个 tick：把每个品种的价格重算为「当前锚点 × (1 + 噪声)」。

        ★ 分数（均分/总分）在本方法中**不因涨跌而变** ——
          这正是用户要的「平时：分数不动，价格围绕均分/10 波动」。
          ⚠️ 唯一例外：**超限分数的回归力**（下面第 0 步）—— 它会改分数，
             但只在“分数已经超过上限”时才会发生（存量脏数据 / 外部写入）。
        """
        # ---- 第 0 步：先收拾超限分数，再算价格 ----
        #   ★ 顺序很重要：锦点价 = 分数 ÷ 10，所以必须先分数、后价格，
        #     否则本帧价格用的是旧分数，会出现“分数已回落但价格没跟上”的一帧。
        self._apply_score_regression()

        for symbol in get_all_symbols():
            self.prices[symbol] = self.anchored_price(symbol)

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
        """施加事件冲击（设计文档 7.3 + 本轮改造）。

        :param event_type: quiz / monthly / final / adaptive / black_swan
        :param symbols:    受影响品种；None = 全部
        :param magnitude:  指定幅度（如导演手动干预）；None = 按概率分布随机抽取
        :return: 冲击后的价格表

        步骤（顺序不可颠倒）：
          1) 逐品种定向 + 取幅度  → 得到统一乘数
          2) **改分数**（均分/总分 = 原值 × 乘数）
          3) **重新锚定价格**（price = 新锚点 × (1 + 噪声)）
          4) 记录元信息（event_tag / directions / magnitudes）

        ★ 方向：文档为 `direction = random.choice([-1, 1])`，即**每个品种独立**随机取正负
          —— 即“数学难、英语易”允许同时发生（Q2：科目间独立）。
          但同一个品种内部，分数与价格**必定同向**（共用同一个乘数）。
        """
        if event_type not in EVENT_TYPES:
            raise ValueError(f"未知事件类型 {event_type!r}")

        target_symbols = self._resolve_symbols(symbols)
        multipliers: Dict[str, Decimal] = {}
        directions: Dict[str, int] = {}

        for symbol in target_symbols:
            # 幅度：未指定则按分布抽样；指定则取绝对值（方向仍随机，保持与文档一致）
            m = abs(magnitude) if magnitude is not None else random_magnitude(event_type)
            # 方向随机（逐品种独立）
            direction = self._rng.choice([-1, 1])
            directions[symbol] = direction

            multiplier = Decimal("1") + Decimal(str(direction * m))
            # 理论上 multiplier 可能为负（若 magnitude > 1），clamp 兜底
            if multiplier <= 0:
                multiplier = Decimal("0.01")
            multipliers[symbol] = multiplier

        # ---- 第 1 步：分数阶跃（均分/总分）----
        # ★ 先改分数、再锚价格：顺序反了的话，价格会先按旧分数跳一次，
        #   下一帧 tick 又按新分数拉回来 —— 玩家会看到“跳一下又弹回”。
        self._apply_quantity_impact(multipliers, rng=self._rng)

        # ---- 第 2 步：价格跳到新锚点附近 ----
        for symbol in target_symbols:
            self.prices[symbol] = self.anchored_price(symbol)

        # ---- 第 3 步：元信息（与 B/C 共用同一套记录逻辑）----
        self.last_event_directions = directions
        self._record_event_meta(multipliers, event_type, directions)
        self.last_event_type = event_type
        return self.snapshot()

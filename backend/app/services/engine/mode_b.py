# 文件路径: backend/app/services/engine/mode_b.py
# 用途: Mode B 趋势 + 扰动引擎 —— 导演拖一条目标路径，系统在路径上叠加随机噪声。
#
# 设计说明（设计文档 5.5 Mode B 目标路径 / 7.4 Mode B 引擎）
# ------------------------------------------------------------------
# 每个 tick 对每个品种：
#   1) 按当前时间在目标路径上**线性插值**，得到目标价 target
#   2) 在当前价上叠加随机噪声
#   3) 向目标价做弱均值回归
#
# 【已确认的累加式公式】（决策 #1：由文档的「赋值式」改为「累加式」）
#     price += random.gauss(0, sigma × price)
#     price += mean_reversion × (target − price)
#
#   与设计文档 7.4 原写法的差别（重要）：
#     文档原文是 price = target + noise —— 噪声作用在**目标价**上，
#     价格被钉死在路径上（等价于 target + noise×(1−mr)，回归几乎不起作用）；
#     本实现改为噪声作用在**当前价**上（累加式），价格可以自由游走，
#     再由均值回归把它缓慢拉向目标路径。
#     这样 Mode B 才是「趋势 + 扰动」的手感，而不是「路径 + 一点毛刺」。
#
#   默认 mr = 0.08，允许范围 0.01 ~ 0.30（决策 #1 确认下限为 0.01，不再允许 0）。
#
# 噪声倍率（sigma_multiplier）默认 1.0（与 Mode A 同强度），导演可调大调小：
#   调大 → 行情更疯狂；调小 → 行情更贴合路径。
#
# 【路径格式】（决策 #3：时间快照序列，按品种分段）
#     {"MAT": [{"t": 0, "p": 8.00}, {"t": 60, "p": 7.95}, ...],
#      "PHY": [{"t": 0, "p": 5.50}, {"t": 60, "p": 5.60}, ...]}
#   · 外层是 dict，键为品种代码
#   · t 是**相对秒数**（相对锚点时刻 anchor_ms），p 是价格
#   · 单个点额外兼容 {"t":..., "price":...} 与 [t, p] 两种写法（宽松解析，便于前端拼数据）
#   · 单品种点数最多保留 MAX_POINTS_PER_SYMBOL 个

from __future__ import annotations

import random
from decimal import Decimal
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from app.services.engine.base import (
    PriceEngine,
    PriceMap,
    clamp_price,
    now_ms,
    quantize_price,
    to_decimal,
)
from app.services.engine.events import EVENT_TYPES, random_magnitude
from app.services.engine.symbols import SYMBOLS, get_all_symbols, get_initial, get_sigma

__all__ = [
    "ModeBEngine",
    "DEFAULT_MEAN_REVERSION",
    "MIN_MEAN_REVERSION",
    "MAX_MEAN_REVERSION",
]

# 均值回归强度（决策 #1：默认 0.08，可调 0.01 ~ 0.30）
DEFAULT_MEAN_REVERSION: Decimal = Decimal("0.08")
MIN_MEAN_REVERSION: Decimal = Decimal("0.01")
MAX_MEAN_REVERSION: Decimal = Decimal("0.30")

# 单个品种路径点的数量上限，防止前端误提交超大数组拖垮 tick
MAX_POINTS_PER_SYMBOL: int = 1000

# 相对秒数 → 毫秒的换算系数（决策 #3：路径里的 t 是相对秒数）
MS_PER_SECOND: Decimal = Decimal("1000")

# 规范化后的路径类型：品种 → [(绝对毫秒, 价格), ...]（按时间升序）
NormalizedPath = Dict[str, List[Tuple[int, Decimal]]]


class ModeBEngine(PriceEngine):
    """Mode B：导演控制趋势 + 随机扰动。

    :param channel_id: 所属频道 ID（仅作标识）
    :param target_path: 初始目标路径，格式见文件头注释（决策 #3：按品种分段的时间快照）
    :param anchor_ms: 路径锚点时间（epoch 毫秒）。为 None 时取当前时间；
                      路径里的 t 是相对秒数，以它为零点换算成绝对时间。
    :param seed: 随机种子（测试复现用）
    """

    mode = "B"

    def __init__(
        self,
        channel_id: Optional[int] = None,
        target_path: Optional[Mapping[str, Any]] = None,
        anchor_ms: Optional[int] = None,
        seed: Optional[int] = None,
    ) -> None:
        super().__init__()
        self.channel_id = channel_id

        # 独立随机源，保证可复现且不干扰其他模块
        self._rng = random.Random(seed)

        # 路径锚点：相对偏移时间的基础
        self.anchor_ms: int = anchor_ms if anchor_ms is not None else now_ms()

        # 噪声倍率与均值回归强度
        self.sigma_multiplier: Decimal = Decimal("1.0")
        self.mean_reversion: Decimal = DEFAULT_MEAN_REVERSION

        # 规范化后的路径：品种 → [(t_ms, price), ...]
        self.target_path: NormalizedPath = {}
        if target_path:
            self.set_target_path(target_path)

    # =======================================================================
    # tick
    # =======================================================================
    def tick(self) -> PriceMap:
        """推进一个 tick：插值目标价 → 在当前价上叠加噪声 → 向目标价均值回归。

        已确认的累加式公式（决策 #1）：
            price += random.gauss(0, sigma × price)
            price += mean_reversion × (target − price)

        与 Mode A 的差异：Mode A 回归目标是**初始价**（永远不动的锚），
        Mode B 回归目标是**目标路径在当前时刻的插值**（随时间移动的趋势）。
        """
        current_ms = now_ms()

        # ---- 第 0 步：先收拾超限分数（回归力）----
        #   ★ Mode B 的价格跟随导演的**目标路径**（不依赖分数），所以这里改变分数
        #     不会直接影响本帧价格 —— 但分数会通过 tick 广播的 averages 字段
        #     送到前端，也会在下次考试时作为新涨幅的起点，因此必须每 tick 维护。
        self._apply_score_regression()

        for symbol in get_all_symbols():
            target = self._interpolate_target(symbol, current_ms)
            price = self.prices[symbol]

            # ---- 第 1 步：在当前价上叠加噪声（累加式）----
            # ⚠️ 噪声标准差基于**当前价**（price），不是目标价（target）。
            #    sigma 是收益率标准差，故价格标准差 = price × sigma × 倍率。
            #    这样价格才能自由游走，而不是被 target 钉住。
            sigma = get_sigma(symbol) * self.sigma_multiplier
            std = float(price * sigma)
            noise = to_decimal(self._rng.gauss(0.0, std))
            price = price + noise

            # ---- 第 2 步：向目标价做弱均值回归 ----
            # mr=0.08 时每 tick 修正 8% 的偏差（约 8.7 个 tick，即 ~4.3 秒走完一半差距）
            #
            # 【精确稳态刻画（供调参参考，已用 2 万 tick 仿真验证）】
            #   递推 p ← p + ε + mr·(target − p − ε)  展开得
            #       p ← (1−mr)·p + (1−mr)·ε + mr·target
            #   噪声增量被 (1−mr) 衰减一次，故价格围绕路径的稳态 RMS 偏离为
            #       σ_RMS = σ·price·(1−mr) / √(2·mr − mr²)
            #   代入 MAT（σ=0.0005、price=9）得：
            #       mr=0.01 → 0.0316（约 0.35% of price）
            #       mr=0.08 → 0.0106（约 0.12%）
            #       mr=0.30 → 0.0044（约 0.05%）
            #   即：mr 越大，价格越贴路径；mr 越小，价格越自由游走。
            price = price + self.mean_reversion * (target - price)

            self.prices[symbol] = quantize_price(clamp_price(price))

        self.tick_index += 1
        return self.snapshot()

    def targets_snapshot(self, at_ms: Optional[int] = None) -> Dict[str, Decimal]:
        """取当前时刻各品种的插值目标价（不含噪声）。

        用途：导演控制台右侧显示「系统现在正瞄准哪里」，便于调试路径设置。
        """
        current_ms = at_ms if at_ms is not None else now_ms()
        return {symbol: self._interpolate_target(symbol, current_ms) for symbol in get_all_symbols()}

    # =======================================================================
    # 路径管理
    # =======================================================================
    def set_target_path(
        self,
        path: Mapping[str, Any],
        anchor_ms: Optional[int] = None,
    ) -> NormalizedPath:
        """设置（整体替换）目标路径。

        :param path: 按品种分段的时间快照，见文件头注释（决策 #3）
        :param anchor_ms: 新的锚点时间；None 表示沿用当前锚点
        :return: 规范化后的路径
        """
        if anchor_ms is not None:
            self.anchor_ms = anchor_ms
        self.target_path = self._normalize_path(path)
        return self.target_path

    def append_points(self, symbol: str, points: Sequence[Any]) -> NormalizedPath:
        """向某个品种的路径末尾追加若干个点（导演边看盘边延长时间轴）。

        追加后重新按时间排序，因此也允许插入更早的时间点。
        """
        if symbol not in SYMBOLS:
            raise KeyError(f"未知品种 {symbol!r}")

        normalized = self._normalize_symbol_points(points)
        existing = self.target_path.get(symbol, [])
        merged = existing + normalized
        merged.sort(key=lambda item: item[0])
        # 截断到上限（保留最近的 MAX_POINTS_PER_SYMBOL 个点）
        self.target_path[symbol] = merged[-MAX_POINTS_PER_SYMBOL:]
        return self.target_path

    def clear_path(self, symbol: Optional[str] = None) -> NormalizedPath:
        """清空路径。传 symbol 只清该品种，不传则清空全部。

        清空后该品种的目标价退回初始价（见 _interpolate_target 的兜底逻辑）。
        """
        if symbol is None:
            self.target_path = {}
        else:
            self.target_path.pop(symbol, None)
        return self.target_path

    def reset_anchor(self, anchor_ms: Optional[int] = None) -> int:
        """重置路径锚点（频道重新开始时调用）。返回新的锚点时间。"""
        self.anchor_ms = anchor_ms if anchor_ms is not None else now_ms()
        return self.anchor_ms

    # =======================================================================
    # 参数调节
    # =======================================================================
    def set_mean_reversion(self, value: float | Decimal | str) -> Decimal:
        """设置均值回归强度，允许区间 0.01 ~ 0.30（决策 #1）。

        :raises ValueError: 超出 0.01~0.30（下限不再是 0：mr=0 会让价格纯随机游走，
                            彻底脱离导演设定的趋势，故按决策禁止）
        """
        v = to_decimal(value)
        if v < MIN_MEAN_REVERSION or v > MAX_MEAN_REVERSION:
            raise ValueError(
                f"均值回归强度必须在 {MIN_MEAN_REVERSION} ~ {MAX_MEAN_REVERSION} 之间，收到 {v}"
            )
        self.mean_reversion = v
        return v

    def set_noise_multiplier(self, value: float | Decimal | str) -> Decimal:
        """设置噪声倍率（设计文档 7.4 的 sigma_multiplier）。

        1.0 = 与 Mode A 同强度；>1 更疯狂；<1 更贴合路径。必须为正。
        """
        v = to_decimal(value)
        if v <= 0:
            raise ValueError(f"噪声倍率必须为正，收到 {v}")
        self.sigma_multiplier = v
        return v

    # 与设计文档字段名一致的别名，避免调用方记两套名字
    set_sigma_multiplier = set_noise_multiplier

    # =======================================================================
    # 手动插针
    # =======================================================================
    def manual_pin(
        self,
        symbol: str,
        pct: float | Decimal | str,
        shift_path: bool = True,
    ) -> PriceMap:
        """导演手动插针：突然的价格变化，幅度由导演输入（文字版 5.5）。

        :param symbol: 品种代码
        :param pct:    幅度，**正负即方向**：0.05 = 瞬间拉高 5%，-0.08 = 瞬间砸低 8%
        :param shift_path: 是否同步平移剩余路径（默认 True，决策 #2 已确认）。

            为什么默认平移：Mode B 的 tick 会向目标路径做均值回归，
            如果只改当前价而不动路径，价格会在随后几秒被拉回原路径，
            导演会看到「插针无效」。平移路径可让插针持续生效。
            需要「插针只闪一下、随后回归原趋势」时，传 shift_path=False。

        :return: 插针后的价格表
        """
        if symbol not in SYMBOLS:
            raise KeyError(f"未知品种 {symbol!r}")

        delta = to_decimal(pct)
        multiplier = Decimal("1") + delta
        if multiplier <= 0:
            raise ValueError(f"插针幅度 {pct} 会导致价格非正，已拒绝")

        self.prices[symbol] = quantize_price(clamp_price(self.prices[symbol] * multiplier))

        if shift_path and symbol in self.target_path:
            self.target_path[symbol] = [
                (t, quantize_price(clamp_price(price * multiplier)))
                for t, price in self.target_path[symbol]
            ]
        elif shift_path:
            # 该品种还没有路径：以「插针后的价格」为起点补一个平铺路径，
            # 否则下一帧就会被 get_initial() 的兜底逻辑拉回初始价，插针白做。
            current_ms = now_ms()
            self.target_path[symbol] = [(current_ms, self.prices[symbol])]

        self.last_event_type = "pin"
        self.last_event_symbols = [symbol]
        self.last_event_tag = "pin"
        self.last_event_directions = {symbol: 1 if delta >= 0 else -1}
        return self.snapshot()

    def manual_pin_all(self, pct: float | Decimal | str, shift_path: bool = True) -> PriceMap:
        """对全部品种同时插针（「大盘整体跳水」这类戏剧效果）。"""
        for symbol in get_all_symbols():
            self.manual_pin(symbol, pct, shift_path=shift_path)
        return self.snapshot()

    # =======================================================================
    # 事件冲击
    # =======================================================================
    def trigger_event(
        self,
        event_type: str,
        symbols: Optional[Iterable[str]] = None,
        magnitude: Optional[float] = None,
        shift_path: bool = True,
    ) -> PriceMap:
        """施加事件冲击（设计文档 7.4：「同 Mode A」）。

        与 Mode A 的差异：施加后默认把剩余路径按同一乘数平移，
        理由同 manual_pin —— 否则事件会在下一帧被目标路径抹掉。

        :param event_type: quiz / monthly / final / adaptive / black_swan
        :param symbols:    受影响品种；None = 全部
        :param magnitude:  幅度；None = 按概率分布抽样
        :param shift_path: 是否同步平移剩余路径
        """
        if event_type not in EVENT_TYPES:
            raise ValueError(f"未知事件类型 {event_type!r}")

        target_symbols = self._resolve_symbols(symbols)
        impacts: Dict[str, Decimal] = {}
        directions: Dict[str, int] = {}

        for symbol in target_symbols:
            m = abs(magnitude) if magnitude is not None else random_magnitude(event_type)
            direction = self._rng.choice([-1, 1])
            directions[symbol] = direction

            multiplier = Decimal("1") + Decimal(str(direction * m))
            if multiplier <= 0:
                multiplier = Decimal("0.01")
            impacts[symbol] = multiplier

        self.last_event_directions = directions

        # ★★ 【分数系统改造】分数（均分/总分）与价格用**同一个乘数**（同向，Q2）
        #   Mode B 的价格规则本轮不变（仍是“当前价 + 噪声 + 向目标路径回归”，
        #   导演设置的趋势优先），但分数必须同步阶跃 —— 否则频道里会出现
        #   “考试说数学均分跌 3%，界面上均分纹丝不动”（本需求要修的就是这个）。
        self._apply_quantity_impact(impacts, rng=self._rng)

        # 先平移路径，再施加冲击。
        # 顺序很重要：两者的乘数作用对象不同（路径 vs 当前价），
        # 先平移路径可以让「路径与当前价的相对关系」保持不变。
        if shift_path:
            current_ms = now_ms()
            for symbol, multiplier in impacts.items():
                path = self.target_path.get(symbol)
                if path:
                    # 只平移「当前时刻之后」的点：历史点已被走过，改它没有意义
                    self.target_path[symbol] = [
                        (t, quantize_price(clamp_price(price * multiplier))) if t >= current_ms else (t, price)
                        for t, price in path
                    ]
                else:
                    # 无路径：以当前价补平铺路径，避免事件被兜底逻辑抹掉
                    self.target_path[symbol] = [(current_ms, self.prices[symbol] * multiplier)]

        result = self._apply_impact(impacts, event_tag=event_type)
        self.last_event_type = event_type
        return result

    # =======================================================================
    # 路径规范化与插值（内部实现）
    # =======================================================================
    def _normalize_path(self, path: Mapping[str, Any]) -> NormalizedPath:
        """把「按品种分段的时间快照」统一成 {品种: [(绝对毫秒, 价格), ...]}。

        输入格式（决策 #3）：
            {"MAT": [{"t": 0, "p": 8.00}, {"t": 60, "p": 7.95}],
             "PHY": [{"t": 0, "p": 5.50}, {"t": 60, "p": 5.60}]}

        · 外层 dict 的键是品种代码，未知品种直接忽略
          （前端可能带着已下架品种一起提交，整批失败会让导演很烦躁）
        · t 是相对秒数，p 是价格
        """
        if not isinstance(path, Mapping):
            raise TypeError(
                f"目标路径必须是「品种 → 点列表」的字典，收到 {type(path).__name__}"
            )

        normalized: NormalizedPath = {}
        for symbol, points in path.items():
            if symbol not in SYMBOLS:
                continue
            cleaned = self._normalize_symbol_points(points)
            if cleaned:
                normalized[symbol] = cleaned
        return normalized

    def _normalize_symbol_points(self, points: Any) -> List[Tuple[int, Decimal]]:
        """规范化单个品种的点序列（决策 #3：t 为相对秒数、p 为价格）。

        主格式：{"t": 60, "p": 7.95}
        兼容写法：{"t": 60, "price": 7.95} / [60, 7.95] / (60, 7.95)
        宽松解析的目的是让前端拼数据时不必再包一层，但语义只有一种：t 是相对秒数。
        """
        if not isinstance(points, (list, tuple)):
            return []

        result: List[Tuple[int, Decimal]] = []
        for point in points:
            t_raw: Any = None
            price_raw: Any = None

            if isinstance(point, Mapping):
                t_raw = point.get("t")
                # 主字段名是 p；兼容 price（早期写的示例里用过）
                price_raw = point.get("p", point.get("price"))
            elif isinstance(point, (list, tuple)) and len(point) >= 2:
                t_raw, price_raw = point[0], point[1]
            else:
                continue

            if t_raw is None or price_raw is None:
                continue

            try:
                t_ms = self._to_absolute_ms(t_raw)
                price = quantize_price(to_decimal(price_raw))
            except (TypeError, ValueError):
                continue  # 单点数据坏掉不该拖垮整条路径

            # 价格必须为正，否则插值出来的目标价没有意义
            if price <= 0:
                continue
            result.append((t_ms, price))

        # 同一时间点重复时保留后写入的（后设置覆盖先设置，符合导演直觉）
        dedup: Dict[int, Decimal] = {}
        for t_ms, price in result:
            dedup[t_ms] = price
        ordered = sorted(dedup.items(), key=lambda item: item[0])
        return ordered[-MAX_POINTS_PER_SYMBOL:]

    def _to_absolute_ms(self, t_raw: Any) -> int:
        """把「相对秒数」换算成绝对 epoch 毫秒（决策 #3：t 是相对秒数）。

        换算：t=0 → anchor_ms；t=60 → anchor_ms + 60000；t=0.5 → anchor_ms + 500。
        （不再做「大数值当绝对时间」的猜測——一个单位、一种语义，避免歧义）
        """
        seconds = to_decimal(t_raw)
        return self.anchor_ms + int(seconds * MS_PER_SECOND)

    def _interpolate_target(self, symbol: str, at_ms: int) -> Decimal:
        """在路径上线性插值出目标价（设计文档 7.4 的 _interpolate_target）。

        边界行为：
          · 没有路径          → 返回初始价（与文档 7.4 的兜底一致）
          · 时间早于首个点    → 取首个点（不外推）
          · 时间晚于最后一个点 → 取最后一个点（**不外推**，路径走完就停在终点）
        """
        points = self.target_path.get(symbol)
        if not points:
            return get_initial(symbol)

        # 只有一个点：整段时间都取该点
        if len(points) == 1:
            return points[0][1]

        # 时间早于起点
        if at_ms <= points[0][0]:
            return points[0][1]

        # 时间晚于终点：停在最后一点（不回拉到初始价，否则路径一结束行情就跳变）
        if at_ms >= points[-1][0]:
            return points[-1][1]

        # 二分查找 at_ms 所在的区间 [i-1, i]
        low, high = 0, len(points) - 1
        while high - low > 1:
            mid = (low + high) // 2
            if points[mid][0] <= at_ms:
                low = mid
            else:
                high = mid

        t0, p0 = points[low]
        t1, p1 = points[high]
        if t1 == t0:  # 理论上不会发生（已去重），防御性处理
            return p1

        # 线性插值：p = p0 + (p1 − p0) × (at − t0) / (t1 − t0)
        ratio = Decimal(at_ms - t0) / Decimal(t1 - t0)
        return quantize_price(p0 + (p1 - p0) * ratio)

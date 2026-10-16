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

import random
import time
from abc import ABC, abstractmethod
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any, Dict, Iterable, List, Mapping, Optional

from app.services.engine.score_limits import (
    apply_positive_change,
    apply_regression,
    clamp_score,
    current_params,
)
from app.services.engine.symbols import (
    CLASS_CODES,
    CLASS_TOTALS,
    PARALLEL_POLITICS_CLASS,
    PRICE_DIVISOR,
    SUBJECT_AVERAGES,
    SUBJECT_CODES,
    SYMBOLS,
    get_all_symbols,
    get_initial,
    get_max_score,
    parallel_politics_bonus_delta,
)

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

        # ★★ 【分数系统改造（2026-10-12）】分数是**状态**，价格由它派生（锚定式）
        #
        #   为什么分数要成为状态：设计意图是「平时分数不动、考试时阶跃，
        #   行情随之跳到新分数对应的价位」。改造前分数只是 symbols.py 里的
        #   Final 常量（全仓 0 个写入点），于是“考试只动价格”成立，
        #   而“考试后分数变”永远不可能发生 —— 前端也就永远显示 81。
        #
        #   两者分开存，是因为量纲不同（均分 80、总分 600）：
        #     · self.averages     —— 科目均分（8 科）
        #     · self.class_totals —— 班级平均总分（3 班）
        #   取值一律经 quantity_of() / anchor_price()，不要在外部直接读写字典
        #   （那是「同一个量两套口径」的起点，参见 docs/09 S8）。
        self.averages: Dict[str, Decimal] = {
            code: SUBJECT_AVERAGES[code] for code in SUBJECT_CODES
        }
        self.class_totals: Dict[str, Decimal] = {
            code: CLASS_TOTALS[code] for code in CLASS_CODES
        }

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

        # ★★ 分数上限保护用的随机源（用在「已到顶 → 强制小幅回落」的那一步：
        #   回落幅度是 -上限×0.5% ~ -上限×2% 的随机值）。
        #
        #   ⚠️ 为什么另建一个，而不是复用子类的 self._rng：
        #     `self._rng` 是 **Mode A/B 子类自己的**（它们需要 seed 可复现），
        #     而基类不能假设子类有它（Mode C 就没有）。
        #     但又必须让**可种子化的引擎保持可复现** —— 所以子类调用时会把自己的
        #     `self._rng` 显式传进来（见 _apply_quantity_impact 的 rng 参数）。
        self._score_rng: random.Random = random.Random()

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
    # ★ 分数（均分 / 总分）状态与锚点价
    # -----------------------------------------------------------------------
    def quantity_of(self, symbol: str) -> Decimal:
        """取该品种的**当前分数**：科目 → 均分，班级 → 平均总分（含政治特化修正）。

        :raises KeyError: 品种不存在
        """
        if symbol in self.averages:
            return self.averages[symbol]
        if symbol in self.class_totals:
            return self.effective_class_total(symbol)
        raise KeyError(f"未知品种 {symbol!r}")

    # -----------------------------------------------------------------------
    # ★ 平行班政治特化（Q3 补充，2026-10-13 拍板）
    # -----------------------------------------------------------------------
    def class_total_adjustment(self, symbol: str) -> Decimal:
        """该班级总分上需要额外的“特化修正量”（目前只有平行班非零）。

        平行班的规则是：总分里的政治那一项用 `min(政治均分 + 4, 50)` 而不是政治均分。
        本方法返回这个替换相对**初始**政治均分的增量：

        ★★ 为什么要“相对初始”——这是本轮的**关键取舍**（详见交付说明）：
          需求里写的是“平行班总分 = 8 科分数加和，其中政治换成 min(政治+4,50)”，
          但**代码里班级总分不是加和**：`CLASS_TOTALS` 初始是 600/545/430，
          而 8 科初始均分之和只有 **499.5** —— 两者对不上。
          若按字面把它当加和，平行班开局总分就会从 545 变成 504，
          进而把开局价从 25.00 变成 23.1（破坏了 A215 “开局价 = 初始价”）。
          用“相对初始”的增量则可以两全：**开局为 0（开局价不变）**，政治一变动总分就跟着变。
        """
        if symbol != PARALLEL_POLITICS_CLASS:
            return Decimal("0")
        politics = self.averages.get("POL")
        if politics is None:  # pragma: no cover - 品种表固定含 POL
            return Decimal("0")
        return parallel_politics_bonus_delta(politics)

    def effective_class_total(self, symbol: str) -> Decimal:
        """班级**对外可见**的总分 = 基础状态 + 政治特化修正，并硬封顶在上限内。

        ★ 为什么要硬封顶：修正量最大 +5（政治 41→46 及以上），
          若基础状态已接近 630，加上修正就会把“总分”顶到 630 以上
          （而“分数不超过上限”是本次上限保护的不变量）。
          因此这里 `clamp_score` 一次，保证对外值恒在 [MIN_SCORE, 630]。
          副作用：接近上限时政治加成会被“吸收”（总分不再变高）—— 可接受且可解释。

        :raises KeyError: 品种不是班级
        """
        base = self.class_totals[symbol]
        adjustment = self.class_total_adjustment(symbol)
        if adjustment == 0:
            return base
        return clamp_score(base + adjustment, get_max_score(symbol))

    def anchor_price(self, symbol: str) -> Decimal:
        """该品种在当前分数下的**锚点价**（价格围绕它在噪声范围内波动）。

        已确认的换算（2026-10-12 拍板）：
          · 科目：锚点价 = 当前均分 ÷ 10
                （与「价格 = 均分/10」的原始设计一致，只是均分从常量变成状态）
          · 班级：锚点价 = 初始价 × (当前总分 ÷ 初始总分)
                （Q4 / P1 落定：总分 +1% → 价格 +1%；素养班 600→606 则 50 → 50.5）

        ★ 为什么班级用**比例**而不是除 10：
          班级价格本来就不是「总分 ÷ 10」（600÷10=60 ≠ 50，见 symbols.py 决策 #6），
          它是独立给定的初始价。所以只能用“分数的相对变化”来驱动。

        :raises KeyError: 品种不存在
        """
        if symbol in self.averages:
            return quantize_price(self.averages[symbol] / PRICE_DIVISOR)
        if symbol in self.class_totals:
            # 初始总分由导入期自检保证 > 0，不会除零。
            # ★ 分子用 effective_class_total：平行班的“政治特化”要能体现在价格上。
            # ★ 分母保持**初始**总分（A215）：因此开局（修正量 = 0）时价格精确等于初始价。
            return quantize_price(
                get_initial(symbol)
                * self.effective_class_total(symbol)
                / CLASS_TOTALS[symbol]
            )
        raise KeyError(f"未知品种 {symbol!r}")

    def _apply_quantity_impact(
        self,
        multipliers: Mapping[str, Decimal],
        *,
        rng: Optional[random.Random] = None,
    ) -> Dict[str, Decimal]:
        """把「事件冲击」作用到均分/总分上（考试事件调用）。

        ★★ 2026-10-16 拍板：分数冲击由**乘性**改为**加法**（方案 4a），
           并在每次事件之后追加一步**均值回归**（方案 2，λ 默认 0.01）。
           总纲：
             ⓪ 加法冲击   Δ = (multiplier − 1) × **初始分**   ← 消掉乘性波动拖累
             ① 涨时软化   只在 Δ > 0 时过 apply_positive_change（天花板）
             ② 硬封顶     分数恒在 [MIN_SCORE, 上限]
             ③ 均值回归   朝初始分轻拉 λ 步                     ← 消掉方差累积

        :param multipliers: 品种代码 → 乘数（1.03 = 分数涨 3%，0.97 = 跌 3%）
        :param rng:         上限回落用的随机源；None = 用基类的 _score_rng。
                            Mode A/B 应传各自的 `self._rng`，这样 seed 依然可复现。
        :return: 实际改动了的 {品种: 新分数}

        ★★ 为什么分数与价格**同向**（Q2 已拍板）：
          “数学难 → 均分跌 3% 且价格跌 3%” 是用户的明确要求。
          两处各自随机取方向就必然出现“分数跌、价格涨”的自相矛盾。
          因此**方向只掷一次**：事件传入的 multiplier 同时决定分数的加减方向
          与价格的乘除方向 —— **同向是结构保证，不是巧合**。
          ⚠️ 4a 之后两者**不再共用同一个公式**：分数走加法
             （Δ = (mult−1) × 初始分），价格仍走乘法（price ×= mult）。
             方向一致、量纲各自合理；不要因为“长得不一样”又改成同一个公式。

        ★ 量化到 4 位小数（与价格同精度）：
          分数会经历多次考试的连乘，不量化的话小数尾巴会累积
          （81 × 1.03 × 0.98 × …），日志与界面会出现 83.43000000000001 这种数。

        ★★ 【分数上限保护（2026-10-13）】三段处理，顺序不可颠倒：
          ① **涨**：先过 `apply_positive_change`（弹性天花板：90% 起衰减；
             已到顶则变成小幅回落）—— 它返回的是**实际 delta**，可能为负；
          ② **跌**：不限制（0 分是合法的“全班交白卷”，下侧只由 MIN_SCORE 兜底）；
          ③ **硬封顶**：最后过一遍 `clamp_score`，保证“分数永远在 [0, 上限]”。

        ★★ 【加法 + 回归（2026-10-16）】在上面的基础上加两步，顺序同样不可颠倒：
          ⓪ 加法冲击（取代原来的 `old × multiplier`）—— 基准取**初始分**；
          ③ 均值回归（硬封顶之后）—— 朝初始分轻拉，修“方差累积”。
          详细理由写在 `_initial_quantity` / `_apply_mean_reversion` 的 docstring 里。

        ⚠️ ③ 会把“考试造成的瞬时超限”直接夹到上限。代价是：`apply_regression`
        （每 tick 拉回超限部分）在**考试路径上不可达**，它只能作用于
        `load_quantities` 载入的存量超限值。这是刻意权衡 ——
        “永远不超限”比“可以瞬时冲顶再慢慢回落”更好解释，
        而且存量数据本来就靠一次性数据修正脚本处理（Q4 方案 B）。
        """
        score_rng = rng if rng is not None else self._score_rng
        changed: Dict[str, Decimal] = {}
        for symbol, multiplier in multipliers.items():
            target = self.averages if symbol in self.averages else (
                self.class_totals if symbol in self.class_totals else None
            )
            if target is None:
                continue

            # ★★ 关于平行班的“政治特化修正”为何**不**参与这里的运算（本轮修过一个真缺陷）：
            #   第一版我把它加进来（按“对外总分”算涨幅、写完再减回去），结果当分数
            #   被大幅下跌压到下限时，写回变成 `MIN_SCORE - 5 = -4.9999` → **总分出现负数**
            #   （F2 当场变红）。
            #   而且它在另一个方向也不安全：修正量为负时，反推回去的 state 会超过上限。
            #   → 改成把修正量**只放在读侧**（effective_class_total）：
            #     · 内部状态永远是 `[MIN_SCORE, 上限]` 内的干净值（不变量好证）；
            #     · 对外值 = `clamp(state + 修正, 上限)`，也不会超上限；
            #     · 代价：涨幅比例按**基础状态**而非“含修正的对总值”算。
            #       修正量最大 5 分、相对 545 只有 0.9%，对软化/上限的判定无实质影响。
            old_value = target[symbol]
            max_score = get_max_score(symbol)
            # ★ 加法冲击的基准 = 该品种的**初始分数**（不是当前值）。
            #   取当前值就是乘性冲击，会带来乘性波动拖累（长期必然下漂）——
            #   详见 _initial_quantity 的 docstring。
            initial_qty = self._initial_quantity(symbol)

            # ---- ⓪ 加法冲击（方案 4a，2026-10-16 拍板）----
            #   Δ = (multiplier − 1) × 初始分，方向与穿过来的 multiplier 一致
            #   （价格那边仍用 multiplier 做乘法，因此两者天然同向）。
            #   例：multiplier=1.03、初始分 80 → Δ = +2.4000（与当前分是多少无关）。
            #   ⚠️ 与乘性的唯一区别：**基准是常数**，因此 E[Δ] = 0 精确成立。
            delta = quantize_price((to_decimal(multiplier) - Decimal("1")) * initial_qty)

            # ---- ① 涨时软化（跌时不限制）----
            #   ★ 只对 delta > 0 调 apply_positive_change：
            #     它的语义就是“把**正向**涨幅软化”，下跌传进去没有意义。
            #   ★ 传 symbol：体育（PE）在那里有特判（Q4：不软化）。
            if delta > 0:
                delta = apply_positive_change(
                    old_value, max_score, delta, symbol=symbol, rng=score_rng
                )
            new_value = quantize_price(old_value + delta)

            # ---- ② 硬封顶（不变量：分数 ∈ [MIN_SCORE, 上限]）----
            new_value = clamp_score(new_value, max_score)

            # ---- ③ 均值回归（方案 2，2026-10-16 拍板）----
            #   朝初始分轻拉一步，把“随机游走”变成“围绕初始分的平稳分布”。
            #   必须在硬封顶之后：否则被夹到上限的分数会在本步被拉下来，
            #   而“到顶”的语义（Q1）要求它先稳稳到顶、再由下一个 tick 的回归力处理。
            new_value = self._apply_mean_reversion(new_value, initial_qty, max_score)

            target[symbol] = new_value
            changed[symbol] = new_value
        return changed

    # -----------------------------------------------------------------------
    # ★ 加法冲击的基准 + 均值回归（2026-10-16 拍板：方案 4a + 方案 2）
    # -----------------------------------------------------------------------
    def _initial_quantity(self, symbol: str) -> Decimal:
        """该品种的**初始分数**（加法冲击的基准，也是均值回归的目标）。

        ★★ 为什么基准必须取“初始分数”，不能取“当前分数”：
          取当前分数就是乘性冲击 ——
              Δ = current × (multiplier − 1) ∝ current
          而“± 同一个比例”的乘性过程带有**确定的负漂移**：
              E[log(1 ± m)] = ½·[log(1+m) + log(1−m)] = ½·log(1 − m²) < 0
          这就是**乘性波动拖累**（volatility drag）：即使方向严格 50/50，
          分数也会**长期必然下跌**。实测 36h 约 −4%（语文 80 → ≈76.8），
          其中黑天鹅（幅度 5%~10%）每命中一次就吃掉约 −0.2%。
          基准改成常数（初始分）后，Δ 与当前值无关 → **E[Δ] = 0 精确成立**，
          拖累彻底消失。

        ★ 副作用（故意接受，且与语义更吻合）：
          高分时**相对**振幅变小（高分难涨）、低分时相对振幅变大（低分容易恢复）。

        ★ 为什么不用 `get_initial`：
          那是**初始价格**（科目 = 均分÷10、班级是独立给定的 50/25/10），
          与“分数”差一个 ÷10（科目）或完全不同的量纲（班级）。
          分数基准必须来自 SUBJECT_AVERAGES / CLASS_TOTALS。

        :raises KeyError: 品种不存在
        """
        if symbol in self.averages:
            return SUBJECT_AVERAGES[symbol]
        if symbol in self.class_totals:
            return CLASS_TOTALS[symbol]
        raise KeyError(f"未知品种 {symbol!r}")

    def _apply_mean_reversion(
        self,
        value: Decimal,
        initial_qty: Decimal,
        max_score: Decimal,
    ) -> Decimal:
        """把分数朝**初始分数**轻拉一步（每个事件后调用一次，方案 2）。

        :param value:       冲击 + 硬封顶之后的分数
        :param initial_qty: 初始均分 / 初始总分（回归目标）
        :param max_score:   该品种的分数上限（回归后仍需封顶）

        公式：`value += λ × (initial_qty − value)`，
        λ = `score_limits.ScoreLimitParams.mean_reversion_rate`（默认 0.01，可配置注入）。

        ★★ 为什么需要它（本轮「分数长期下漂」诊断的**第二半**修复）：
          方案 4a 只消掉了**确定性**漂移（E[Δ]=0），但随机游走的**方差**
          仍随时间线性增长 —— 实测 36h 标准差约 ±19 分。
          于是“偶然被砸出的极端低分”会被**永久保留**，长期看依旧不像
          “围绕开局分的平稳分布”。
          回归项把过程从**随机游走**变成**围绕初始分的平稳分布**（OU 过程），
          方差不再累积：偏离会被温和地收回。

        ★ 参数直觉（λ=0.01）：
          · 偏离 20 分 → 一次事件回拉 0.2 分；
          · “记忆长度”≈ 1/λ = 100 个事件；
          · 偏离半衰期 ≈ ln2 / λ ≈ 69 个事件 ≈ 6 小时（小测间隔 150s 计）。

        ★ λ = 0 表示**关闭回归**（此时只剩 4a 的效果）—— 供测试隔离与对比实验使用。

        ★ 只在**事件路径**上调用：tick 依然不改分数，保持“平时分数不动”的设计。
        ★ 三种模式共用：分数是 A/B/C 的共有状态，与“价格由谁决定”无关。
        """
        lambda_rate = current_params().mean_reversion_rate
        if lambda_rate <= 0:
            return value
        reverted = quantize_price(value + lambda_rate * (initial_qty - value))
        # 回归后仍可能越界（极端参数下），再封顶一次，保住“分数恒在区间内”的不变量
        return clamp_score(reverted, max_score)

    def _apply_score_regression(self) -> Dict[str, Decimal]:
        """对**超过上限**的分数施加回归力（每 tick 调用一次）。

        :return: 实际被拉回了的 {品种: 新分数}（空字典 = 本 tick 没人超限）

        ★★ 为什么需要有它（否则存量数据会“卡在天上”）：
          Q4 方案 B 是用脚本一次性 clamp 历史数据；但如果脚本没跑（或跑了之后又被
          别人的旧快照覆盖），超限分数就会一直停在那里 ——
          而它会导致“均分 54.4 / 满分 50”这种界面，且**价格也跟着超上限**。
          本方法让引擎自己慢慢治好：每个 tick 拉回超限部分的 5%。

        ★ 为什么要“温和”而不是直接夹到上限：
          超限分数对应超限价格，而玩家可能持有该品种的仓位。
          一瞬间夹到上限 = 价格瞬间跳变 = 持仓浮盈亏瞬间变一大截（可能直接被强平）。
          温和拉回把这笔冲击摊到 ~14 个 tick（约 7 秒），玩家能看见它在动。

        ★ 三个模式都调它：
          分数是三种模式**共有**的状态（科目均分/班级总分），
          与“价格由谁决定”无关。
          ⚠️ 唯一差异：Mode C 的价格是导演手动的，因此分数的回落
             **不会**带动价格 —— 这是已拍板规则（A216：Mode C 改价不改分数），
             不要在 Mode C 里“顺手”把价格拉回锦点。
        """
        pulled: Dict[str, Decimal] = {}
        for score_map in (self.averages, self.class_totals):
            for symbol, value in score_map.items():
                max_score = get_max_score(symbol)
                # ★ 班级的回归用**基础状态**与上限比较（不把政治修正算进去）：
                #   修正量最大 +5 且已被 effective_class_total 封顶，
                #   若把修正算进回归，会出现“政治一变就把总分往下拉”的奇怪耦合。
                if value <= max_score:
                    continue
                new_value = apply_regression(value, max_score)
                if new_value != value:
                    score_map[symbol] = new_value
                    pulled[symbol] = new_value
        return pulled

    def snapshot_averages(self) -> Dict[str, Decimal]:
        """当前 8 科均分的快照（浅拷贝，防止外部改写引擎状态）。"""
        return dict(self.averages)

    def snapshot_class_totals(self) -> Dict[str, Decimal]:
        """当前 3 班平均总分的快照（**含平行班政治特化**，与对外口径一致）。

        ★ 返回对外值（而不是内部基础状态）的原因：接口与 WS 都读这里，
          若这里返回基础状态、而 `anchor_price` 用对外值，就会出现
          “总分显示 545、但价格按 550 算”这类两套口径（S8）。
        """
        return {code: self.effective_class_total(code) for code in self.class_totals}

    def snapshot_quantities(self) -> Dict[str, Decimal]:
        """全部 11 个品种的当前分数（科目均分 + 班级总分）—— 供广播/接口。

        ★ 为什么合并成一个映射（而不是两个字段）：
          WS 的 tick 载荷只带一个 `averages`，且它的键集与 prices **完全对齐**，
          前端可以用跟价格一模一样的写法处理；分两个字段的话，
          前端就得记得两个都读，漏一个又是“数据在写、只缺出口”。
        """
        merged: Dict[str, Decimal] = dict(self.averages)
        merged.update(self.snapshot_class_totals())
        return merged

    def snapshot_quantities_as_float(self) -> Dict[str, float]:
        """分数的 float 版本（专供 JSON / WebSocket 序列化）。"""
        return {symbol: float(value) for symbol, value in self.snapshot_quantities().items()}

    def load_quantities(
        self,
        averages: Optional[Mapping[str, Any]] = None,
        class_totals: Optional[Mapping[str, Any]] = None,
    ) -> None:
        """从快照恢复分数（进程重启 / 从 Redis 回填时使用）。

        · 只接受已知品种，未知代码忽略（防止脏数据污染引擎）
        · 非正值忽略（宁可用初始值，也不能让分数变成 0 或负数）

        ★★ 【分数上限保护（2026-10-13）：这里**不**对超限值硬夹紧，这是刻意的】
          它保留“载入一个超限值”的能力，而那正是 `_apply_score_regression()`
          的**可达路径**：存量超限数据会在接下来的每个 tick 被温和拉回，
          而不是一闪而过的“跳变”（Q4 方案 B 的温和版）。
          若这里也夹紧，回归力就彻底没有输入，会退化成死代码。
          ⚠️ 代价：刚重启的短暂时间内，界面可能仍显示超限分数（然后逐 tick 回落）。
             要**立即**修正存量数据，请跑 `scripts/clamp_scores.py`（Q4 方案 B）。
        """
        for source, target in ((averages, self.averages), (class_totals, self.class_totals)):
            if not source:
                continue
            for symbol, value in source.items():
                if symbol not in target:
                    continue
                try:
                    parsed = to_decimal(value)
                except (ValueError, TypeError):
                    continue
                if parsed > 0:
                    target[symbol] = quantize_price(parsed)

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
        """把全部品种恢复为初始价格与**初始分数**（账号/频道重置用）。

        ★ 分数必须一起重置：否则会出现「重置了价格，却还留着上次考试降下来的 78」，
          而锚定式 tick 下一帧又把价格拉回 7.8 —— 表现成「重置没生效」。
        """
        self.prices = {symbol: get_initial(symbol) for symbol in get_all_symbols()}
        self.averages = {code: SUBJECT_AVERAGES[code] for code in SUBJECT_CODES}
        self.class_totals = {code: CLASS_TOTALS[code] for code in CLASS_CODES}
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
    def _record_event_meta(
        self,
        impacts: Mapping[str, Decimal],
        event_tag: Optional[str],
        directions: Optional[Mapping[str, int]] = None,
    ) -> None:
        """记录本次事件的元信息（供 ticks.event_tag / 广播 / 新闻使用）。

        ★ 抽出来的原因：Mode A 改造后**不再走 _apply_impact 乘价格**
          （它改成「改分数 → 重新锚定价格」），但元信息必须与 B/C 完全一致，
          否则 A 的事件就不会被落库/广播打标。两处各写一遍就是两套口径。
        """
        self.last_event_symbols = list(impacts.keys())
        self.last_event_magnitudes = {
            symbol: abs(multiplier - Decimal("1")) for symbol, multiplier in impacts.items()
        }
        self.last_event_tag = event_tag
        if directions is not None:
            self.last_event_directions = dict(directions)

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

        self._record_event_meta(impacts, event_tag)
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

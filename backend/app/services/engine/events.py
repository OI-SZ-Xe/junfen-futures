# 文件路径: backend/app/services/engine/events.py
# 用途: 事件生成逻辑 —— 触发条件、受影响品种、幅度分布、冲突裁决。
#
# 设计说明（设计文档 5.3 事件触发 / 7.6 事件触发）
# ------------------------------------------------------------------
# 五种事件：小测 quiz、月考 monthly、期末 final、适应性考试 adaptive、黑天鹅 black_swan。
#
# 【幅度分布】
#   设计文档 7.3 的 _random_magnitude 把分布写死在 Mode A 引擎里，
#   但 7.4 的 Mode B 明确写了「同 Mode A」，且文字版 5.3 把分布描述为事件本身的属性。
#   因此这里把分布提取为**唯一真源**，Mode A / B 共用，避免两处数字日后改歪。
#   表内数值逐条抄自设计文档 7.3 的 _random_magnitude，未做任何改写。
#
# 【区间是 [min, max) 还是 [min, max]】
#   Python 的 random.uniform(a, b) 取闭区间，与文档写法一致，照抄。
#
# 【为什么用 (概率, 下限, 上限) 元组而不是嵌套 if-elif】
#   元组表可以逐个断言「概率之和 = 1.0」，写错立刻报错；
#   嵌套 if 写漏一个分支是静默的，会悄无声息地改变分布。

from __future__ import annotations

import random
from dataclasses import dataclass, field
from typing import Any, Dict, Final, List, Optional, Sequence, Tuple

from app.services.engine.symbols import get_all_symbols

__all__ = [
    "EVENT_TYPES",
    "EVENT_LABELS",
    "MAGNITUDE_BANDS",
    "EVENT_INTERVALS_S",
    "BLACK_SWAN_CHECK_INTERVAL_S",
    "BLACK_SWAN_PROB",
    "BLACK_SWAN_COOLDOWN_S",
    "EVENT_PRIORITY",
    "NEWS_COUNT_RANGE",
    "GeneratedEvent",
    "random_magnitude",
    "event_symbol_count",
    "pick_event_symbols",
    "generate_event",
    "resolve_conflicts",
    "roll_black_swan",
    "assert_bands_consistent",
]

# ===========================================================================
# 事件类型
# ===========================================================================
# ⚠️ 注意是 "black_swan" 带下划线（设计文档 7.6：EVENT_TYPES = [...]）
EVENT_TYPES: Final[List[str]] = ["quiz", "monthly", "final", "adaptive", "black_swan"]

# 中文名，供新闻文案、广播、前端展示使用
EVENT_LABELS: Final[Dict[str, str]] = {
    "quiz": "小测",
    "monthly": "月考",
    "final": "期末",
    "adaptive": "适应性考试",
    "black_swan": "黑天鹅",
}

# ===========================================================================
# 幅度分布（百分比小数：0.0075 = 0.75%）
# 每项为 (累计概率区间长度, 下限, 上限)，同一事件的概率之和必须为 1.0
# ===========================================================================
MAGNITUDE_BANDS: Final[Dict[str, Tuple[Tuple[float, float, float], ...]]] = {
    # 小测：80% ≤0.75% ｜ 15% 0.75%~1.25% ｜ 5% 2%~3%
    "quiz": (
        (0.80, 0.0, 0.0075),
        (0.15, 0.0075, 0.0125),
        (0.05, 0.02, 0.03),
    ),
    # 月考：75% ≤1% ｜ 20% 1%~1.75% ｜ 5% 2.5%~3%
    "monthly": (
        (0.75, 0.0, 0.01),
        (0.20, 0.01, 0.0175),
        (0.05, 0.025, 0.03),
    ),
    # 期末：分布同月考，幅度 ×1.5（1%→1.5%，1.75%→2.625%，2.5%→3.75%，3%→4.5%）
    # 决策 #4：第 2 档上限精确取 1.75%×1.5 = 2.625%，即 0.02625（不再用文档示例里的 0.026 近似值）
    "final": (
        (0.75, 0.0, 0.015),
        (0.20, 0.015, 0.02625),
        (0.05, 0.0375, 0.045),
    ),
    # 适应性考试：分布同月考，幅度 ×2（1%→2%，1.75%→3.5%，2.5%→5%，3%→6%）
    "adaptive": (
        (0.75, 0.0, 0.02),
        (0.20, 0.02, 0.035),
        (0.05, 0.05, 0.06),
    ),
    # 黑天鹅：90% 5%~7.5% ｜ 10% 7.5%~10%
    "black_swan": (
        (0.90, 0.05, 0.075),
        (0.10, 0.075, 0.10),
    ),
}

# ===========================================================================
# 触发间隔（秒）
# ---------------------------------------------------------------------------
# 【本文件的定位：结构 + 默认值的真源，**不是**配置的读取方】
#   本包（app/services/engine/）有一条硬约束：**只依赖 Python 标准库**
#   （见 engine/__init__.py）。因此这里**不能** import app.core.config ——
#   那会把 pydantic 拖进来，并让「纯计算单元」的行为依赖进程环境。
#
#   于是采用**依赖注入**（docs/08 的 A25）：
#     · 本文件保留常量 = **默认值**（与设计文档一致，也让引擎能脱离应用单独使用）
#     · 键集（哪些事件类型）由 EVENT_INTERVALS_S 定义，这是**结构真源**
#     · 真正的运行值由 app 层从 settings 组装后传进来
#         - 事件间隔：tasks/event_task._configured_intervals()
#         - 黑天鹅概率/冷却：tasks/event_task 作为入参传给 roll_black_swan()
#   测试会逐键比对「配置组装结果的键集」与 EVENT_INTERVALS_S，
#   防止以后新增事件类型却忘记加配置项。
# ===========================================================================
EVENT_INTERVALS_S: Final[Dict[str, int]] = {
    "quiz": 150,      # 小测：每 2 分半钟
    "monthly": 450,   # 月考：每 7 分半钟
    "final": 900,     # 期末：每 15 分钟
    "adaptive": 1800,  # 适应性考试：每 30 分钟
}

# 黑天鹅：每 600s（10 分钟）掷一次骰子，1% 概率触发；
# 且「每小时最多触发一次」（文字版 5.3）→ 冷却 3600s
# 这三个值同样是**默认值**，运行值由 app 层注入（见上）。
BLACK_SWAN_CHECK_INTERVAL_S: Final[int] = 600
BLACK_SWAN_PROB: Final[float] = 0.01
BLACK_SWAN_COOLDOWN_S: Final[int] = 3600

# ===========================================================================
# 冲突裁决优先级（文字版 5.4 冲突规则）
# ---------------------------------------------------------------------------
# 文档给了三条规则：
#   1) 小测和月考同时刷新 → 不出月考（即小测优先）
#   2) 黑天鹅和月考同时刷新 → 黑天鹅优先
#   3) 期末和适应性考试覆盖月考
# 这三条合起来等价于一个全序：黑天鹅 > 适应性 > 期末 > 小测 > 月考。
# 决策 #5：已确认「期末 vs 适应性同时到点时适应性优先」，即下列顺序即为最终规则。
# ===========================================================================
EVENT_PRIORITY: Final[Tuple[str, ...]] = ("black_swan", "adaptive", "final", "quiz", "monthly")

# 一个事件生成 1~3 条新闻（文字版 5.3：事件触发时，系统还会生成一到三条新闻）
NEWS_COUNT_RANGE: Final[Tuple[int, int]] = (1, 3)


# ===========================================================================
# 事件描述对象
# ===========================================================================
@dataclass
class GeneratedEvent:
    """一次「已生成待施加」的事件。

    注意与 models/channel_events.py 的持久化模型区分：
    本对象是内存中的**待施加指令**，落库那条由 service 层从它转换而来。

    magnitude 为 None 表示「幅度尚未确定」，由引擎按分布随机抽取
    （Mode C 由导演指定幅度时会带具体值）。
    """

    type: str
    symbols: List[str] = field(default_factory=list)
    magnitude: Optional[float] = None

    def as_dict(self) -> Dict[str, Any]:
        """转成可直接广播 / 落库的字典。"""
        return {
            "type": self.type,
            "label": EVENT_LABELS.get(self.type, self.type),
            "symbols": list(self.symbols),
            "magnitude": self.magnitude,
        }

    @property
    def label(self) -> str:
        """事件中文名，如 "quiz" → "小测"。"""
        return EVENT_LABELS.get(self.type, self.type)


# ===========================================================================
# 幅度抽样
# ===========================================================================
def random_magnitude(event_type: str) -> float:
    """按已确认的概率分布随机抽取事件幅度（百分比小数，恒为非负）。

    返回值只表示**幅度大小**，方向由调用方决定（Mode A 随机取正负）。
    例如返回 0.03 表示「3%，方向待定」。

    :raises KeyError: 事件类型未知
    """
    bands: Sequence[Tuple[float, float, float]] = MAGNITUDE_BANDS[event_type]

    # 按累计概率挑选档位。
    # 注意：这里用「先随机再比较累计和」而不是预先算好累计表，
    # 好处是便于单独调试某一档；浮点误差由最后的档位兜底处理。
    roll = random.random()
    cumulative = 0.0
    for probability, low, high in bands:
        cumulative += probability
        if roll < cumulative:
            return random.uniform(low, high)

    # 浮点累计可能差一丁点（如 0.9999999999），落到最后一档
    _, low, high = bands[-1]
    return random.uniform(low, high)


def event_symbol_count(event_type: str, pool_size: int) -> int:
    """该事件影响多少个品种（设计文档 7.6 的 count 规则）。

    - 小测：1~2 个
    - 月考：2~4 个
    - 期末 / 适应性：全部品种
    - 黑天鹅：1 个 ~ 全部（文字版 5.3「随机选择一个或全部科目」）

    :param pool_size: 候选品种池大小
    """
    if event_type == "quiz":
        count = random.randint(1, 2)
    elif event_type == "monthly":
        count = random.randint(2, 4)
    elif event_type in ("final", "adaptive"):
        count = pool_size  # 全部
    elif event_type == "black_swan":
        count = random.randint(1, pool_size) if pool_size > 0 else 0
    else:
        count = 1

    # 不能超过候选池大小（例如导演限定只在小范围品种里触发期末）
    return max(0, min(count, pool_size))


def pick_event_symbols(event_type: str, symbols_pool: Optional[Sequence[str]] = None) -> List[str]:
    """随机抽取该事件影响的品种列表（不重复，保持随机顺序）。"""
    pool: List[str] = list(symbols_pool) if symbols_pool else get_all_symbols()
    if not pool:
        return []
    count = event_symbol_count(event_type, len(pool))
    return random.sample(pool, count)


def generate_event(
    event_type: str,
    symbols_pool: Optional[Sequence[str]] = None,
    magnitude: Optional[float] = None,
) -> GeneratedEvent:
    """生成一次事件（设计文档 7.6）。

    :param event_type:   quiz / monthly / final / adaptive / black_swan
    :param symbols_pool: 候选品种池，默认全部 11 个品种
    :param magnitude:    指定幅度；None 表示交由引擎按分布随机抽取

    :raises ValueError: 事件类型非法
    """
    if event_type not in EVENT_TYPES:
        raise ValueError(f"未知事件类型 {event_type!r}，可选：{', '.join(EVENT_TYPES)}")

    return GeneratedEvent(
        type=event_type,
        symbols=pick_event_symbols(event_type, symbols_pool),
        magnitude=magnitude,
    )


# ===========================================================================
# 冲突裁决
# ===========================================================================
def resolve_conflicts(pending: Sequence[str]) -> Tuple[Optional[str], List[str]]:
    """同一时刻多个事件同时到点时的裁决（文字版 5.4 冲突规则）。

    :param pending: 同时到点的事件类型列表（可含重复）
    :return: (胜出的事件类型 或 None, 被覆盖掉的事件类型列表)

    实现方式：按 EVENT_PRIORITY 全序取最高者。
    该全序与文档三条规则一致（且期末 vs 适应性按决策 #5 定为适应性优先）：
        黑天鹅 > 适应性 > 期末 > 小测 > 月考
      · 小测 vs 月考      → 小测胜（规则 1：不出月考）✅
      · 黑天鹅 vs 月考    → 黑天鹅胜（规则 2）✅
      · 期末 / 适应性 vs 月考 → 前者胜（规则 3：覆盖月考）✅
      · 期末 vs 适应性    → 适应性胜（决策 #5）
    """
    if not pending:
        return None, []

    unknown = [event for event in pending if event not in EVENT_PRIORITY]
    if unknown:
        raise ValueError(f"未知事件类型：{', '.join(sorted(set(unknown)))}")

    winner = min(pending, key=lambda event: EVENT_PRIORITY.index(event))
    superseded = sorted({event for event in pending if event != winner})
    return winner, superseded


def roll_black_swan(
    last_trigger_ms: Optional[int],
    now: int,
    *,
    prob: Optional[float] = None,
    cooldown_s: Optional[int] = None,
) -> bool:
    """判定本次检查是否触发黑天鹅。

    :param last_trigger_ms: 上次黑天鹅触发时间（epoch 毫秒）；None 表示从未触发
    :param now:             当前时间（epoch 毫秒）
    :param prob:            触发概率；**None 表示用模块默认值**（BLACK_SWAN_PROB）。
                            由 app 层传入配置值（见文件头「依赖注入」说明）。
    :param cooldown_s:      冷却秒数；None 表示用模块默认值（BLACK_SWAN_COOLDOWN_S）

    两条约束叠加：
      1) 每 10 分钟（BLACK_SWAN_CHECK_INTERVAL_S）掷一次骰子，1% 概率
      2) 每小时最多触发一次（文字版 5.3）→ 距上次不足 3600s 直接否决

    第 1 条的「每 10 分钟」由调度器控制调用频率（见 tasks/event_task.py），
    本函数只负责概率与冷却判定，保持纯函数、便于单测。

    ⚠️ 为什么用「可选入参」而不是直接读 settings：
       本包只依赖标准库（见 engine/__init__.py）。用入参既能让配置生效，
       又不破坏这个不变量，也不影响既有调用方（不传就用默认值）。
    """
    effective_prob = BLACK_SWAN_PROB if prob is None else prob
    effective_cooldown = BLACK_SWAN_COOLDOWN_S if cooldown_s is None else cooldown_s

    if last_trigger_ms is not None:
        elapsed_s = (now - last_trigger_ms) / 1000
        if elapsed_s < effective_cooldown:
            return False
    return random.random() < effective_prob


# ===========================================================================
# 自检：概率之和必须为 1.0
# ===========================================================================
def assert_bands_consistent() -> None:
    """校验每个事件的概率之和为 1.0，且区间上下限合法。

    模块导入时自动执行。写错概率分布会立刻暴露，而不是等到线上行情诡异地偏斜。
    """
    for event_type in EVENT_TYPES:
        if event_type not in MAGNITUDE_BANDS:
            raise ValueError(f"事件 {event_type} 缺少幅度分布")
        bands = MAGNITUDE_BANDS[event_type]
        total = sum(probability for probability, _, _ in bands)
        # 浮点求和必然有误差，容差给 1e-9
        if abs(total - 1.0) > 1e-9:
            raise ValueError(f"事件 {event_type} 概率之和应为 1.0，实际 {total}")
        for probability, low, high in bands:
            if probability <= 0:
                raise ValueError(f"事件 {event_type} 出现非正概率 {probability}")
            if low > high:
                raise ValueError(f"事件 {event_type} 区间颠倒：[{low}, {high}]")
            if low < 0:
                raise ValueError(f"事件 {event_type} 出现负幅度下限 {low}")


assert_bands_consistent()

# 文件路径: backend/app/services/engine/score_limits.py
# 用途: 分数的**上限保护** —— 弹性天花板（涨幅软化）+ 到顶回落 + 每 tick 回归力。
#
# 背景（为什么需要这个模块）
# ------------------------------------------------------------------
#   分数系统改造（2026-10-12）只做了「锚定」：价格 = 当前分数 ÷ 10。
#   但**没做上限** —— 均分可以涨到超过满分（实测已出现政治均分 54.4 > 50）、
#   班级总分可以涨到超过 100%（素养班 731.1 > 600）。
#   后果不只是数字难看：价格 = 分数 ÷ 10，分数没有天花板 ⇒ **价格也没有天花板**，
#   而“均分超过满分”在语义上根本不成立。
#
# 已拍板的规则
# ------------------------------------------------------------------
#   Q1  各科上限 = 满分（语文 120 / 数学 100 / 英语 100 / 政治 50 /
#                      历史 70 / 物理 70 / 化学 70 / 体育 50）
#   Q2  班级总分上限 = 初始值（素养班 600 / 平行班 545 / 差班 430）
#   Q3  上限处理 = **硬封顶 + 弹性天花板**（不是“到顶就停”）：
#         · 接近上限（90%+）→ 涨幅衰减
#         · 达到/超过上限 → 施加回归力，缓和跌下来
#   Q4  历史超限数据 = 方案 B：只把超限的分数 clamp 到上限（不重置玩家浮盈亏）
#       —— 由 `scripts/clamp_scores.py` 一次性处理，不在本模块里。
#
# ★★ 本模块的位置与依赖纪律
# ------------------------------------------------------------------
#   本文件属于 **engine 包**，因此**只允许依赖标准库**（外加同包内的模块）。
#   ⚠️ 绝不要在这里 `from app.core.config import get_settings` ——
#      那会让引擎包依赖应用配置，破坏“引擎可独立单测 / 可被脚本直接 import”的性质。
#   参数由**包外**的桥接层注入：`app/services/score_config.py`（启动时调用
#   `configure_score_limits()`）。因此本模块里的参数是**模块级可变状态**，
#   且所有函数都在**调用时**读取它（不是在 import 时固化）——
#   这样才能“先建引擎、后读配置”也不会失效。
#
# ★★ 为什么涨跌不对称（涨要软化、跌不限制）
# ------------------------------------------------------------------
#   分数的语义是「真实考试成绩」：满分是**物理上限**，而 0 分是**可能出现**的
#   （全班交白卷）。因此只有上侧需要保护。下侧由 MIN_SCORE 兜底（不许 ≤ 0，
#   否则“价格 = 分数 ÷ 10”会得到非正价格，交易/保证金/盈亏全部失去意义）。

from __future__ import annotations

import random
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Dict, Final, Mapping, Optional

from app.services.engine.symbols import (
    CLASS_CODES,
    SUBJECT_CODES,
    get_max_score,
    soft_ceiling_overrides,
)

__all__ = [
    "MIN_SCORE",
    "PE_HARD_CEILING_DROP_MAX",
    "PE_SYMBOL",
    "ScoreLimitParams",
    "configure_score_limits",
    "current_params",
    "reset_params",
    "apply_positive_change",
    "apply_regression",
    "clamp_score",
    "ratio_of",
    "is_over_limit",
    "assert_score_limits_available",
]


# ===========================================================================
# 安全下限
# ===========================================================================
#: 分数的绝对下限。与价格引擎的 MIN_PRICE 同源：分数绝不允许 ≤ 0，
#: 否则 anchor_price() 会得到非正价格。取一个比最小初始均分（41）小 5 个数量级的值，
#: 正常行情永远不会触及 —— 它的作用是「防御性兜底」，不是玩法参数。
MIN_SCORE: Final[Decimal] = Decimal("0.0001")

#: 分数量化精度：与价格一致（4 位小数）。
#: 分数会经历多次考试的连乘，不量化的小数尾巴会累积成 83.43000000000001。
SCORE_QUANT: Final[Decimal] = Decimal("0.0001")


# ===========================================================================
# 参数（由 app/services/score_config.py 注入）
# ===========================================================================
@dataclass
class ScoreLimitParams:
    """上限保护的全部可调参数（默认值 = 已拍板值）。

    :ivar soft_ceiling_ratio:   软化起点（0.90 = 到 90% 开始衰减涨幅）。
                                ⚠️ 它是**未被 per-symbol 覆盖的品种**的默认值（即各科）。
    :ivar soft_ceiling_overrides: ★ 2026-10-16 新增：**按品种覆盖**的软化起点
                                （当前 = 3 个班级 + 体育 = 0.99，由 symbols.py 提供）。
    :ivar hard_ceiling_drop_min: 已到顶时的最小回落幅度（占**上限**的比例）
    :ivar hard_ceiling_drop_max: 已到顶时的最大回落幅度（占**上限**的比例）
    :ivar regression_rate:      每个 tick 拉回「超限部分」的比例

    ★ 注意 hard_ceiling_drop_* 的单位是「占**上限**的比例」，不是占当前分数：
      `-上限 × 0.005` 对数学(100) 是 -0.5 分，对语文(120) 是 -0.6 分。
      这与人读的“回落 0.5%~2%”一致（因为百分比本来就是相对满分的）。
    """

    soft_ceiling_ratio: Decimal = Decimal("0.90")
    # ★★ 2026-10-16 拍板：软化起点**按品种**区分（班级 + 体育 = 0.99，各科 = 全局默认）。
    #   默认值直接取自品种表（symbols.soft_ceiling_overrides()）—— 保持单真源：
    #   “哪个品种用 0.99”这个事实只在 symbols.py 里写一次（S8）。
    #   ⚠️ 用 default_factory：字典是可变对象，不能用作普通默认值。
    soft_ceiling_overrides: Dict[str, Decimal] = field(default_factory=soft_ceiling_overrides)
    hard_ceiling_drop_min: Decimal = Decimal("0.005")
    hard_ceiling_drop_max: Decimal = Decimal("0.02")
    regression_rate: Decimal = Decimal("0.05")
    # ★ Q2（2026-10-13 拍板）：每 tick 回归的**最小步长**（单位 = 分数，不是比例）。
    #   0.01 = 百分之一分。默认 0.01。
    regression_min_step: Decimal = Decimal("0.01")
    # ★★ 2026-10-16 拍板（方案 2 · 均值回归）：**每次事件之后**朝初始分回归的强度 λ。
    #   公式：分数 += λ × (初始分 − 分数)
    #   0    = 关闭回归（只剩加法冲击的效果，便于测试隔离与对比）
    #   0.07 = **默认（2026-10-16 拍板）**：偏离 20 分 → 一次回拉 1.4 分；
    #          “记忆长度”≈ 1/λ = 14.3 个事件；偏离半衰期 ≈ ln2/λ ≈ 9.9 个事件 ≈ 0.8 小时。
    #   ★ 为什么从 0.05 提到 0.07：0.05 下**素养班仍有 −7.09 的残留下漂**（超过 5 分阀值）；
    #     λ=0.07 让 36h 偏移全部达标（素养班 −4.49 / 平行班 +1.01 / 体育 −0.59），
    #     而 λ=0.10（素养班 −2.58）被认为“太拴死”。
    #   ⚠️ 只作用于**事件路径**（tick 不改分数，保持“平时分数不动”的设计）。
    mean_reversion_rate: Decimal = Decimal("0.07")

    def soft_ceiling_for(self, symbol: str) -> Decimal:
        """取**该品种**的软化起点：有 per-symbol 覆盖就用它，否则用全局默认。

        ★ 事件路径上的唯一取值入口。`apply_positive_change` 调它，
          不要在业务代码里再写一遍 `overrides.get(symbol, global)`（S8）。
        """
        override = self.soft_ceiling_overrides.get(symbol)
        if override is None:
            return self.soft_ceiling_ratio
        return override


#: ★ 体育（PE）的“到顶回落”上限，**与其它科目不同**（Q4 补充，2026-10-13 拍板）。
#
#   已拍板的伪代码是：`if symbol == 'PE': ... return -max_score * random.uniform(0.005, 0.01)`
#   —— 下界用的是通用参数 `hard_ceiling_drop_min`，上界单独是 **0.01**（而不是通用的 0.02）。
#   因此这里只额外记“PE 的上界”，保持单真源（若改通用下界，PE 会跟着改）。
#   ⚠️ 上限保护里“体育的幅度更小”与它的 sigma 最小（0.0001）是同一个设计意图：
#      体育是“稳定科目”，不跟其它科目一起大涨大跌。
PE_HARD_CEILING_DROP_MAX: Final[Decimal] = Decimal("0.01")

#: 体育的品种代码（Q4 特判用）。
PE_SYMBOL: Final[str] = "PE"


#: 当前生效的参数。⚠️ 是**可变模块状态**，故意如此（见文件头“依赖纪律”）。
_PARAMS: ScoreLimitParams = ScoreLimitParams()


def configure_score_limits(
    *,
    soft_ceiling_ratio: object = None,
    hard_ceiling_drop_min: object = None,
    hard_ceiling_drop_max: object = None,
    regression_rate: object = None,
    regression_min_step: object = None,
    mean_reversion_rate: object = None,
    soft_ceiling_overrides: object = None,
) -> ScoreLimitParams:
    """注入参数（由包外的桥接层在启动时调用；也可由测试直接调用）。

    · 传 `None` 的项保持原值（便于只覆盖关心的那一个）
    · 传入 float/str 一律经 `Decimal(str(x))` 转换（float 必须经 str 中转，
      否则 0.005 会变成 0.005000000000000000104…，见 base.to_decimal 的说明）
    · 会做**范围校验**：非法值直接抛 ValueError（宁可启动失败，也不要静默失效）

    :param regression_min_step: 可选，见 ScoreLimitParams
    :param mean_reversion_rate: 可选，均值回归强度 λ（每次事件后朝初始分回拉的比例）
    :param soft_ceiling_overrides: 可选，**按品种覆盖**软化起点。
                                  传 `{品种代码: 比例}`（值可为 Decimal/float/str）。
                                  传 `None` = 保持当前（默认来自品种表）。
                                  传 `{}` = **清空覆盖**（全部品种用全局默认）—— 测试对比用。
    :return: 生效后的参数对象（便于调用方打日志/断言）
    :raises ValueError: 任一参数越界
    """
    global _PARAMS

    def _to_decimal(value: object) -> Optional[Decimal]:
        if value is None:
            return None
        if isinstance(value, Decimal):
            return value
        # ★ float 必须经 str()：Decimal(0.005) 会带二进制误差尾巴
        return Decimal(str(value))

    current = _PARAMS
    soft = _to_decimal(soft_ceiling_ratio)
    drop_min = _to_decimal(hard_ceiling_drop_min)
    drop_max = _to_decimal(hard_ceiling_drop_max)
    rate = _to_decimal(regression_rate)
    min_step = _to_decimal(regression_min_step)
    mean_rev = _to_decimal(mean_reversion_rate)

    # ---- ★ 按品种覆盖的软化起点（2026-10-16）----
    # 语义：None = 保持当前；{} = 清空（全部用全局默认）；{code: ratio} = 覆盖。
    overrides: Optional[Dict[str, Decimal]] = None
    if soft_ceiling_overrides is not None:
        if not isinstance(soft_ceiling_overrides, Mapping):
            raise TypeError(
                "soft_ceiling_overrides 必须是「品种代码 → 比例」的映射，"
                f"收到 {type(soft_ceiling_overrides).__name__}"
            )
        parsed: Dict[str, Decimal] = {}
        known = set(SUBJECT_CODES) | set(CLASS_CODES)
        for code, value in soft_ceiling_overrides.items():
            if code not in known:
                # ⚠️ 未知品种直接报错而不是忽略：拼错代码时“静默不生效”
                #   会让调用方以为参数已生效（doc 09 S1 那一族）。
                raise ValueError(
                    f"soft_ceiling_overrides 含未知品种 {code!r}，"
                    f"可选：{', '.join(sorted(known))}"
                )
            ratio = _to_decimal(value)
            if ratio is None or not (Decimal("0") < ratio < Decimal("1")):
                raise ValueError(
                    f"{code} 的 soft_ceiling_ratio 必须在 (0, 1) 之间，实际 {value!r}"
                )
            parsed[code] = ratio
        overrides = parsed

    # ---- 校验（每一项都要过，错误信息说清“为什么”） ----
    if soft is not None and not (Decimal("0") < soft < Decimal("1")):
        raise ValueError(
            f"SCORE_SOFT_CEILING_RATIO 必须在 (0, 1) 之间，实际 {soft}"
            "（=0 表示一分开涨就衰减；=1 表示永不衰减，两者都不是“软化”）"
        )
    if drop_min is not None and not (Decimal("0") < drop_min <= Decimal("1")):
        raise ValueError(f"SCORE_HARD_CEILING_DROP_MIN 必须在 (0, 1]，实际 {drop_min}")
    if drop_max is not None and not (Decimal("0") < drop_max <= Decimal("1")):
        raise ValueError(f"SCORE_HARD_CEILING_DROP_MAX 必须在 (0, 1]，实际 {drop_max}")
    if drop_min is not None and drop_max is not None and drop_max < drop_min:
        raise ValueError(
            f"回落区间颠倒：min({drop_max}) 不得大于 max({drop_min})"
            "—— 否则 random.uniform 会拿到反向区间（Python 允许，但这不是本意）"
        )
    if rate is not None and not (Decimal("0") < rate <= Decimal("1")):
        raise ValueError(
            f"SCORE_REGRESSION_RATE 必须在 (0, 1]，实际 {rate}"
            "（=0 表示永不拉回；>1 会过冲成负数）"
        )
    # ★ Q2：最小步长。允许 0（= 关掉最小步长，恢复“量化驻点”旧行为），但不允许负。
    if min_step is not None and min_step < 0:
        raise ValueError(
            f"SCORE_REGRESSION_MIN_STEP 不得为负，实际 {min_step}"
            "（0 表示不加最小步长，此时 4 位小数量化会让回归停在上限附近不再动）"
        )
    # ★ 2026-10-16：均值回归强度。允许 0（= 关闭回归），但上界必须 < 1：
    #   λ ≥ 1 会让 分数 += λ×(初始−分数) 直接**过冲到初始分另一侧甚至变成负数**。
    if mean_rev is not None and not (Decimal("0") <= mean_rev < Decimal("1")):
        raise ValueError(
            f"SCORE_MEAN_REVERSION_RATE 必须在 [0, 1)，实际 {mean_rev}"
            "（=0 表示关闭回归；≥1 会过冲成负分）"
        )

    _PARAMS = ScoreLimitParams(
        soft_ceiling_ratio=soft if soft is not None else current.soft_ceiling_ratio,
        soft_ceiling_overrides=(
            overrides if overrides is not None else current.soft_ceiling_overrides
        ),
        hard_ceiling_drop_min=(
            drop_min if drop_min is not None else current.hard_ceiling_drop_min
        ),
        hard_ceiling_drop_max=(
            drop_max if drop_max is not None else current.hard_ceiling_drop_max
        ),
        regression_rate=rate if rate is not None else current.regression_rate,
        regression_min_step=(
            min_step if min_step is not None else current.regression_min_step
        ),
        mean_reversion_rate=(
            mean_rev if mean_rev is not None else current.mean_reversion_rate
        ),
    )
    return _PARAMS


def current_params() -> ScoreLimitParams:
    """当前生效的参数（供日志、接口、测试读取）。"""
    return _PARAMS


def reset_params() -> ScoreLimitParams:
    """恢复默认参数（测试夹具用，避免用例之间互相污染）。"""
    global _PARAMS
    _PARAMS = ScoreLimitParams()
    return _PARAMS


# ===========================================================================
# 小工具
# ===========================================================================
def ratio_of(score: Decimal, max_score: Decimal) -> Decimal:
    """分数占上限的比例（1.0 = 正好到顶）。

    ★ 调用方应在**边界判断**时用同一个值，不要各算一遍：
      本项目已有过“同一个量两套口径”的事故（docs/09 S8），
      而这里的分母（上限）是最容易被写错的地方（科目是满分、班级是初始总分）。
    """
    if max_score <= 0:
        # 上限非正属于配置错误；此处不抛异常，返回 1 让“已在顶部”的保护生效，
        # 避免在 500ms 热路径上因为一个配置错误把整个 tick 打挂。
        return Decimal("1")
    return score / max_score


def is_over_limit(score: Decimal, max_score: Decimal) -> bool:
    """是否**严格超过**上限（恰好等于不算，见 apply_regression 的说明）。"""
    return score > max_score


def clamp_score(score: Decimal, max_score: Decimal) -> Decimal:
    """**硬封顶**：把分数限制在 `[MIN_SCORE, max_score]` 内。

    这是“分数永远在 [0, 满分]”这条不变量的**最后一道**保证，
    用在：载入外部数据 / 管理端写入 / 一次性数据修正脚本。
    ⚠️ **不是**无条件在每处写入都调用 —— 见 `apply_regression` 的说明
    （若在事件路径也硬夹紧，回归力就永远不会被触发，“弹性天花板”就退化成“撞墙”）。
    """
    value = score.quantize(SCORE_QUANT)
    if value < MIN_SCORE:
        return MIN_SCORE
    if value > max_score:
        return max_score.quantize(SCORE_QUANT)
    return value


# ===========================================================================
# 1) 涨时的软化（事件/涨幅）
# ===========================================================================
def apply_positive_change(
    average: Decimal,
    max_score: Decimal,
    delta: Decimal,
    *,
    symbol: str,
    rng: Optional[random.Random] = None,
) -> Decimal:
    """把**正向**涨幅按“弹性天花板”软化，返回**实际应施加的 delta**。

    :param average:   当前分数（均分 / 平均总分）
    :param max_score: 该品种的分数上限
    :param delta:     原始涨幅（> 0；调用方应只在 delta > 0 时调用）
    :param symbol:    ★ 品种代码（**必填关键字参数**）—— 体育（PE）走特判，
                      因此本函数**需要知道是哪个品种**。设计成必填而不是可空：
                      调用方漏传时直接报 TypeError，而不是静默地“把体育当普通科目处理”。
    :param rng:       随机源；None = 用 `random.uniform`（全局）。传独立 Random 可复现
    :return: 实际 delta（可能被衰减、也可能变成**负数**——见“已到顶”分支）

    四段行为（照已拍板的算法）：
      · **体育（PE）不走软化**（Q4）：只要未到上限就原样返回；
        一旦 `>= 上限` 则强制回落（幅度上限比其他科目小，见 PE_HARD_CEILING_DROP_MAX）；
      · ratio >= 1.0  → **已到顶**（Q1：`>=`，正好到上限也算）：
                        不再上涨，而是强制小幅回落 `-上限×U(0.5%, 2%)`；
      · ratio >= 0.9  → **接近上限**：涨幅按 `(1-ratio)/0.1` 线性衰减；
      · 其余          → 不衰减。

    ★★ 为什么“已到顶”要返回**负数**而不是 0：
      返回 0 等于“到顶就停”—— 而需求明确说**不是**到顶就停，
      而是“达到/超过上限 → 施加回归力，缓和跌下来”。

    ★ 衰减系数为什么用**线性**：线性衰减的固定点是 1.0 且 f(r) < 1（r < 1 时）——
      也就是说**光靠衰减，分数可以无限逼近上限但永不越过**，再加上硬封顶就是双保险。

    ★★ 体育为何特判（Q4，已拍板“体育不软化”）：
      体育开局 49/50 = 98%，已在通用软化区（90%）内 —— 若走通用规则，
      它的涨幅系数会一直只有 0.2 并迅速趋 0，表现为“**体育均分几乎永远不动**”。
      用户要的是“体育涨到 50 才回落”，因此对体育**取消软化**。
      代价：体育会比别的科目更快顶到 50（但到顶后仍然回落，不会卡死）。
    """
    params = _PARAMS
    uniform = rng.uniform if rng is not None else random.uniform

    # ---- 体育特判（Q4）：不软化 ----
    if symbol == PE_SYMBOL:
        if average >= max_score:
            # 到顶回落：幅度上限比通用科目小（已拍板伪代码里的 uniform(0.005, 0.01)）
            # ⚠️ 把下界/上界排序后再传给 uniform：参数可配，若有人把通用下界配得比 PE 上限还大，
            #    不排序会拿到“反向区间”（Python 允许，但不是本意）。
            low = min(params.hard_ceiling_drop_min, PE_HARD_CEILING_DROP_MAX)
            high = max(params.hard_ceiling_drop_min, PE_HARD_CEILING_DROP_MAX)
            drop = uniform(float(low), float(high))
            return -(max_score * Decimal(str(drop)))
        return delta

    ratio = ratio_of(average, max_score)

    if ratio >= Decimal("1"):
        # ---- 已到顶：强制小幅回落（Q1：`>=`，正好到上限也触发）----
        drop = uniform(
            float(params.hard_ceiling_drop_min),
            float(params.hard_ceiling_drop_max),
        )
        return -(max_score * Decimal(str(drop)))

    if ratio >= params.soft_ceiling_for(symbol):
        # ---- 接近上限：线性衰减 ----
        #   ★ 2026-10-16：起点**按品种**取（班级/体育 0.99，各科 0.90）。
        #     旧实现用全局参数 —— 对“开局就占上限 95%”的素养班而言，
        #     等于从第 0 秒就把涨幅打 0.476 折，于是它结构性下漂（docs/09 S27 附录）。
        #   dampening = (1 - ratio) / (1 - soft)
        #   ratio = soft 时 = 1.0（全额），ratio = 1 时 = 0.0（完全不给涨）
        soft = params.soft_ceiling_for(symbol)
        span = Decimal("1") - soft
        if span <= 0:  # pragma: no cover - 由 configure 的校验排除
            return delta
        dampening = (Decimal("1") - ratio) / span
        if dampening < 0:
            dampening = Decimal("0")
        return delta * dampening

    return delta


# ===========================================================================
# 2) 每 tick 的回归力（防跳变）
# ===========================================================================
def apply_regression(average: Decimal, max_score: Decimal) -> Decimal:
    """把**达到或超过上限**的分数按规则拉回（每个 tick 调用一次）。

    :return: 拉回后的分数（未达上限时原样返回）

    ★★ 2026-10-13 拍板的两处修改（Q1 + Q2）：
      Q1 【触发条件改了】原来是 `average >  max_score`（严格大于），
         现在是 `average >= max_score`（**正好到上限也触发**）。
         而恰好到上限时 `excess = 0`，光靠比例算出的是 0 —— 所以 Q1 必须与 Q2 一起看。
      Q2 【加了最小步长】`step = max(excess × rate, regression_min_step)`（默认 0.01 分）。
         两者合起来才得到“**涨到 100% → 下一个 tick 开始回落**”这个效果：
            恰好 100.00 → excess=0 → step 取最小步长 0.01 → 99.99。

    ★★ 由此**修掉了上一轮的“量化驻点”缺陷**：
      改之前，回归量在 4 位小数下会被四舍五入掉（超限量 0.001 时 5% = 0.00005 → 舍回原位），
      于是分数会停在上限 + 0.0010 **再也不动**（实测 200 tick 与 400 tick 完全相同）。
      加了最小步长后，每次至少降 0.01 > 量化步长 0.0001，必然跨过量化台阶：
            100.0010 → 99.9910 → 已在上限**之下** → 回归停止。
      即现在会**精确地落到上限之下**，不再有 1e-5 量级的残留。

    ⚠️ 注意一个因此而来的**预期行为**：分值**恰好**在上限时，会被拉低一个最小步长
    （100.00 → 99.99）。也就是说顶部不是一个固定点，而是一个**极小幅度的振荡**
    （再遇到正向考试又会把它推回上限附近）。这是 Q1 直接要求的结果，测试 D2/D8b 钉住了它。

    ★ 收敛速度（供调参参考）：超限量按 `(1-rate)` 衰减，
      rate=0.05 时半衰期 = ln0.5 / ln0.95 ≈ **13.5 个 tick ≈ 6.8 秒**（tick = 500ms）。
      即“超过上限的部分，约 7 秒减半”。
    """
    if average < max_score:
        return average

    excess = average - max_score
    step = excess * _PARAMS.regression_rate
    # ★ Q2：最小步长 —— 防“超限量太小、乘完之后被 4 位小数量化四舍五入掉 → 永不动”
    if step < _PARAMS.regression_min_step:
        step = _PARAMS.regression_min_step

    pulled = average - step
    # 不得跌到安全下限以下（极端情况下 min_step 比分数本身还大）
    if pulled < MIN_SCORE:
        pulled = MIN_SCORE
    return pulled.quantize(SCORE_QUANT)


# ===========================================================================
# 3) 自检
# ===========================================================================
def assert_score_limits_available() -> None:
    """校验“每个品种都能查到上限”，查不到就抛异常。

    什么时候跑：模块导入时自动执行（见文件末尾）。
    ★ 为什么要在导入期就查：缺上限时的表现是**静默的**——
      分数可以无限涨，没有任何报错，直到有人发现“均分 54.4 > 满分 50”。
      导入期失败能让这种错误在**服务启动瞬间**暴露。
    """
    for code in list(SUBJECT_CODES) + list(CLASS_CODES):
        limit = get_max_score(code)
        if limit is None or limit <= 0:
            raise ValueError(f"{code} 的分数上限不可用：{limit!r}")


# 模块导入即自检（与 symbols.py 的 assert_symbol_table_consistent 同一套路）
assert_score_limits_available()

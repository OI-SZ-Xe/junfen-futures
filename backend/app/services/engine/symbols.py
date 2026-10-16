# 文件路径: backend/app/services/engine/symbols.py
# 用途: 品种定义表 + 查询函数。全系统唯一的品种真源（single source of truth）。
#
# 设计说明（设计文档 5.1 品种定义 / 7.2 品种定义）
# ------------------------------------------------------------------
# 共 11 个品种 = 8 个科目 + 3 个班级。
#
# 【科目价格 = 均分 ÷ 10】
#   语文 均分 80 → 8.00 ｜ 数学 81 → 8.10 ｜ 英语 85 → 8.50 ｜ 政治 41 → 4.10
#   历史 53.5 → 5.35 ｜ 物理 55 → 5.50 ｜ 化学 55 → 5.50 ｜ 体育 49 → 4.90
#   这个换算关系由 assert_symbol_table_consistent() 在导入时强制校验，
#   防止以后有人手改价格却没同步均分。
#
# 【班级价格不是均分÷10】（决策 #6 已确认）
#   素养班 50.00（平均总分 600）、平行班 25.00（545）、差班 10.00（430）。
#   600÷10=60 ≠ 50，所以班级价格是**独立给定**的初始值，不参与「均分÷10」换算。
#
#   当前实现：班级价格与科目一样走**独立随机游走**（各自用自己的 sigma），
#   即 CLS1/CLS5/CLS8 的价格完全由 sigma 驱动的随机过程决定，
#   与「班级平均总分」暂时没有任何数值关联。
#   CLASS_TOTALS 仅作登记备查，不参与运算。
#   总分浮动逻辑（把总分变化比例映射到班级价格）待后续确认后再接入。
#
# 【波动率 sigma】各科万分之五（0.0005）；体育万分之一（0.0001）；
#   素养班万分之二（0.0002）；平行班万分之五（0.0005）；差班千分之一（0.001）。
#   注意 sigma 是**收益率**标准差，实际价格波动 = price × sigma
#   （见引擎 tick：delta ~ N(0, price × sigma)）。

from __future__ import annotations

from decimal import Decimal
from typing import Any, Dict, Final, List

__all__ = [
    "SYMBOLS",
    "SUBJECT_AVERAGES",
    "CLASS_TOTALS",
    "PRICE_DIVISOR",
    "SUBJECT_CODES",
    "CLASS_CODES",
    "get_sigma",
    "get_initial",
    "get_initial_average",
    "get_initial_class_total",
    "get_max_score",
    "get_max_price",
    "DEFAULT_SOFT_CEILING_RATIO",
    "get_soft_ceiling_ratio",
    "soft_ceiling_overrides",
    "CLASS_TOTAL_MAX",
    "PARALLEL_POLITICS_CLASS",
    "PARALLEL_POLITICS_BONUS",
    "parallel_politics_score",
    "parallel_politics_bonus_delta",
    "get_all_symbols",
    "get_name",
    "get_type",
    "is_subject",
    "is_class",
    "assert_symbol_table_consistent",
]


# ===========================================================================
# 品种定义表
# 结构严格对齐设计文档 7.2：{name, initial, type, sigma}
# initial 与 sigma 一律用 Decimal —— 价格与波动率绝不能碰 float，
# 否则 0.0001 这类常量会在二进制浮点里变形，累积到几万 tick 后肉眼可见。
# ===========================================================================
SYMBOLS: Final[Dict[str, Dict[str, Any]]] = {
    # ---------------- 8 个科目（type=subject） ----------------
    # 【★★ 分数上限改造（2026-10-13）：新增 max_score = **满分】**
    #   它是均分的**硬上限**（Q1：各科上限 = 满分），对应价格上限 = max_score ÷ 10。
    #   ⚠️ 与 initial 区分开：initial 是**开局价**，max_score 是**天花板**。
    #   取值一律走 get_max_score()，不要在外部直接读字典（那是 S8 的开头）。
    "CHN": {"name": "语文", "initial": Decimal("8.00"), "type": "subject", "sigma": Decimal("0.0005"), "max_score": Decimal("120")},
    "MAT": {"name": "数学", "initial": Decimal("8.10"), "type": "subject", "sigma": Decimal("0.0005"), "max_score": Decimal("100")},
    "ENG": {"name": "英语", "initial": Decimal("8.50"), "type": "subject", "sigma": Decimal("0.0005"), "max_score": Decimal("100")},
    "POL": {"name": "政治", "initial": Decimal("4.10"), "type": "subject", "sigma": Decimal("0.0005"), "max_score": Decimal("50")},
    "HIS": {"name": "历史", "initial": Decimal("5.35"), "type": "subject", "sigma": Decimal("0.0005"), "max_score": Decimal("70")},
    "PHY": {"name": "物理", "initial": Decimal("5.50"), "type": "subject", "sigma": Decimal("0.0005"), "max_score": Decimal("70")},
    "CHE": {"name": "化学", "initial": Decimal("5.50"), "type": "subject", "sigma": Decimal("0.0005"), "max_score": Decimal("70")},
    "PE":  {"name": "体育", "initial": Decimal("4.90"), "type": "subject", "sigma": Decimal("0.0001"), "max_score": Decimal("50"), "soft_ceiling_ratio": Decimal("0.99")},
    # ---------------- 3 个班级（type=class） ----------------
    # ⚠️ 班级**没有** max_score 字段 —— 它的上限是「初始平均总分」（Q2），
    #   因此由 CLASS_TOTALS **派生**（见 get_max_score）。
    #   ★ 为什么不在这里再写一份 600/545/430：同一个事实存两处就是 S8
    #     （两套口径），改了一处另一处不变，而失败是静默的。
    "CLS1": {"name": "素养班", "initial": Decimal("50.00"), "type": "class", "sigma": Decimal("0.0002"), "soft_ceiling_ratio": Decimal("0.99")},
    "CLS5": {"name": "平行班", "initial": Decimal("25.00"), "type": "class", "sigma": Decimal("0.0005"), "soft_ceiling_ratio": Decimal("0.99")},
    "CLS8": {"name": "差班",   "initial": Decimal("10.00"), "type": "class", "sigma": Decimal("0.001"), "soft_ceiling_ratio": Decimal("0.99")},
}

# 【★★ 分数系统改造（2026-10-12）：均分/总分从「常量」变成「状态」】
#   本表里的两个字典现在是**初始值**，不是当前值：
#     · SUBJECT_AVERAGES —— 初始科目均分（语文 80 … 体育 49）
#     · CLASS_TOTALS     —— 初始班级平均总分（素养 600 / 平行 545 / 差班 430）
#   运行期的「当前均分 / 当前总分」由引擎持有（PriceEngine.averages / .class_totals），
#   考试事件会改动它们，并向 Redis 镜像持久化。详见：
#     · engine/base.py     —— 状态与锚点价换算（anchor_price）
#     · engine/mode_a.py   —— 锚定式 tick（价格 = 锚点 × (1 + 噪声)）
#     · services/market.py —— 均分/总分的 Redis 镜像
#   ⚠️ 因此 **本文件的这两个字典不再代表“现在的分数”**，只代表“开局时的分数”。
#      想要“现在是多少”一律走 market.get_average() / market.get_class_total()。
# ===========================================================================

# 科目初始均分（文字版 5.1）。
# ★ 改造前它只用于校验「价格 = 均分 ÷ 10」；现在它还是引擎状态的平均分**初始值**。
SUBJECT_AVERAGES: Final[Dict[str, Decimal]] = {
    "CHN": Decimal("80"),
    "MAT": Decimal("81"),
    "ENG": Decimal("85"),
    "POL": Decimal("41"),
    "HIS": Decimal("53.5"),
    "PHY": Decimal("55"),
    "CHE": Decimal("55"),
    "PE":  Decimal("49"),
}

# 班级平均总分基准（文字版 5.1）。600 / 545 / 430。
# ★ 改造后：班级价格**跟随总分比例浮动**（Q4 / P1 已落定）：
#     班级价格锚点 = 初始价 × (当前总分 ÷ 初始总分)
#   因此它不再是“仅作登记”，而是与 SUBJECT_AVERAGES 对等的**状态初始值**。
CLASS_TOTALS: Final[Dict[str, Decimal]] = {
    "CLS1": Decimal("600"),
    "CLS5": Decimal("545"),
    "CLS8": Decimal("430"),
}

# 常用分组，避免各处重复推导
SUBJECT_CODES: Final[List[str]] = [code for code, meta in SYMBOLS.items() if meta["type"] == "subject"]
CLASS_CODES: Final[List[str]] = [code for code, meta in SYMBOLS.items() if meta["type"] == "class"]

# 价格换算基数：各科价格 = 均分 ÷ 10
PRICE_DIVISOR: Final[Decimal] = Decimal("10")


# ===========================================================================
# ★★ 软化起点（弹性天花板的起点）—— **按品种**区分（2026-10-16 拍板）
# ---------------------------------------------------------------------------
# 【为什么需要 per-symbol】
#   旧实现里软化起点是一个**全局常量**（0.90）。但各品种的「初始分 / 上限」比例
#   差得很远，于是同一个 0.90 对不同品种的后果完全不同：
#
#     品种          初始/上限      占比     开局是否已在软化区（≥ 90%）
#     CLS1 素养班    600/630      95.2%   ★ 是！→ 从第 0 秒起涨幅就打 0.476 折
#     PE  体育       49/50        98.0%   ★ 是！（不过 PE 另有“不软化”特判）
#     CLS5 平行班    545/630      86.5%   接近（涨一点就进）
#     ENG 英语       85/100       85.0%   接近
#     MAT 数学       81/100       81.0%   接近
#
#   后果（4a+2 之后、软化仍为全局 0.90 时的 36h 蒙特卡洛实测，λ=0.01）：
#     CLS1 均值 −45.5 分、CLS5 −13.8 分 —— 科目都在 ±2.8 内，只有它们出问题。
#   机制：**涨幅被削、跌幅不设限** → 结构性下偏。
#   （与 docs/09 S27 是同一族问题，但成因不同：S27 是“乘性波动拖累”，
#     这里是“开局就落在软化区，上行被吃掉”。）
#
# 【拍板内容】
#   · 各科（CHN/MAT/ENG/POL/HIS/PHY/CHE）：0.90（不变）
#   · 三个班级（CLS1/CLS5/CLS8）与体育（PE）：**0.99**
#   理由：
#     1) 班级现货是**分红资产**（素养 5% / 平行 2.5% / 差班 1% 每 5 分钟）。
#        它的分数是“班级平均总分”——一个本该能涨到满分的量（上限 630 = 8 科满分和），
#        却因为“开局占比 95.2%”被软化逻辑长期往下压，属于**建模错误**；
#        分红资产长期阴跌会直接损害玩家对“生息资产”的预期。
#     2) 体育是“**稳定股**”（sigma 0.0001，最小）。
#
# 【单真源】
#   每个品种的值**只写在上面那张表里**（有覆盖的品种写 `soft_ceiling_ratio`，
#   没写的用 `DEFAULT_SOFT_CEILING_RATIO`）。取值一律走 `get_soft_ceiling_ratio()`，
#   不要在业务代码里写 `SYMBOLS[x].get("soft_ceiling_ratio", 0.90)` —— 那就是 S8（两处口径）。
# ===========================================================================

#: 未被 per-symbol 覆盖的品种使用的软化起点（= 各科的默认值 0.90）。
#: ⚠️ 这个值是“代码默认”；运行期可由环境变量 `SCORE_SOFT_CEILING_RATIO` 覆盖
#: （对应 app/core/config.py 的 `SCORE_SOFT_CEILING_RATIO_DEFAULT` 与 services/score_config.py 的桥接）。
DEFAULT_SOFT_CEILING_RATIO: Final[Decimal] = Decimal("0.90")


# ===========================================================================
# 班级总分上限（Q3，2026-10-13 拍板：**三个班都是 630**）
# ===========================================================================
# 630 = 8 科满分之和 = 120+100+100+50+70+70+70+50。
#
# ★★ 为什么**推导**而不是写死 Decimal("630")：
#   用户给的理由就是“8 科满分和”—— 那它是一条**规则**，不是常数。
#   写死的话，将来改任何一科的满分（比如语文变 150），班级上限会静默地停在 630，
#   而“8 科满分和”已经变成 660 —— 这正是 docs/09 S8「同一个量两套口径」。
#   推导写法让上限自动跟随，并让“为什么是 630”在代码里自证。
# ⚠️ 本值当前 = 630（脚本/测试有断言钉住）。
CLASS_TOTAL_MAX: Final[Decimal] = sum(
    (SYMBOLS[code]["max_score"] for code in SUBJECT_CODES), Decimal("0")
)


# ===========================================================================
# 平行班的「政治特化」（Q3 补充，2026-10-13 拍板）
# ===========================================================================
# 平行班总分里，政治那一项不直接用政治均分，而用：
#     平行班政治分 = min(政治均分 + 4, 50)
# （50 = 政治满分，从 max_score 推导，不写死）
#
# ★ 为什么只给平行班：这是**班级特征**（平行班政治相对占优），素养/差班用原始均分。
# ★ 封顶取政治满分的意义：加成不能把单科分数推过满分（否则“某科分 > 满分”这种荒谬数就会出现，
#   而那正是本次上限保护要消除的东西）。

#: 平行班在品种表里的代码（“平行班政治分”只作用于这个班）
PARALLEL_POLITICS_CLASS: Final[str] = "CLS5"

#: 平行班政治加成
PARALLEL_POLITICS_BONUS: Final[Decimal] = Decimal("4")


def parallel_politics_score(politics_average: Decimal) -> Decimal:
    """**平行班**总分里“政治”那一项的取值：`min(政治均分 + 4, 政治满分)`。

    已拍板的四条例子（测试里逐条钉住）：
        政治 41 → 45     （41 + 4，未触顶）
        政治 46 → 50     （46 + 4 = 50，恰好触顶）
        政治 47 → 50     （封顶）
        政治 50 → 50     （封顶）

    ★ 本函数是**纯函数**（只依赖入参 + 品种表），因此可以被测试直接调用，
      不依赖引擎实例 —— 这是“特化规则只有一处实现”的前提。
    """
    return min(politics_average + PARALLEL_POLITICS_BONUS, _politics_max_score())


def _politics_max_score() -> Decimal:
    """政治满分（从品种表推导，不写死 50）。"""
    return SYMBOLS["POL"]["max_score"]


def parallel_politics_bonus_delta(politics_average: Decimal) -> Decimal:
    """平行班政治特化带来的**增量**（相对**初始**政治均分）。

    ★★ 为什么要“相对初始”而不是直接用 `parallel_politics_score()`：
      班级总分（`CLASS_TOTALS`）在本系统里是**独立状态**（初始 600/545/430），
      **不是**「8 科均分加和」—— 两者对不上：初始 8 科均分之和只有 **499.5**。
      （这一点很重要，容易误解；推导见交付说明。）
      因此如果把 `min(政治+4,50)` 直接当作总分里的一项，就会把开局总分从 545 推到 504，
      进而把平行班开局价从 25.00 推到 23.1 —— 而 A215 明确保证「开局价 = 初始价」。

      用“相对初始”的增量就可以两全：
        · **开局时增量为 0**（政治 = 41 → 45，减自身 → 0）→ 开局价仍精确等于 25.00；
        · 政治**变动**时总分跟着动（这才是特化想要的效果）。

    ⚠️ 这是本轮**唯一一处需要你确认的判断**（需求描述与代码模型不一致，
       我选了“不改变开局状态”的那一侧）。详见交付说明第二节。
    """
    initial_politics = SUBJECT_AVERAGES["POL"]
    return parallel_politics_score(politics_average) - parallel_politics_score(initial_politics)


# ===========================================================================
# 查询函数（设计文档 7.2 明确要求这三个）
# ===========================================================================
def get_sigma(symbol: str) -> Decimal:
    """取品种的收益率标准差。

    取值：各科 0.0005；体育 0.0001；素养班 0.0002；平行班 0.0005；差班 0.001。
    ⚠️ 返回的是**收益率**标准差，不是价格标准差 —— 实际 delta = price × sigma × N(0,1)。

    :raises KeyError: 品种代码不存在
    """
    return SYMBOLS[symbol]["sigma"]


def get_initial(symbol: str) -> Decimal:
    """取品种的初始价格（新频道、新引擎的起算价）。

    ⚠️ 这是**开局价**，不是当前价。要当前价请用 market.get_current_price()
       或引擎实例的 get_price()。锚定式下当前价会围绕「当前均分÷10」波动。

    :raises KeyError: 品种代码不存在
    """
    return SYMBOLS[symbol]["initial"]


def get_initial_average(symbol: str) -> Decimal:
    """取**科目**的初始均分（开局分数）。

    非科目（班级）会抛 KeyError —— 班级对应的是「平均总分」，用 get_initial_class_total。
    ⚠️ 这是初始值；当前均分由引擎持有，请用 market.get_average()。

    :raises KeyError: 品种不是科目
    """
    return SUBJECT_AVERAGES[symbol]


def get_initial_class_total(symbol: str) -> Decimal:
    """取**班级**的初始平均总分（开局总分）。

    :raises KeyError: 品种不是班级
    """
    return CLASS_TOTALS[symbol]


def get_max_score(symbol: str) -> Decimal:
    """取品种的**分数上限**（均分 / 平均总分的天花板）。

    Q1（已拍板）：**各科上限 = 满分**
        语文 120 / 数学 100 / 英语 100 / 政治 50
        历史 70 / 物理 70 / 化学 70 / 体育 50
    Q3（2026-10-13 追加拍板）：**三个班的上限都是 630**
        （= 8 科满分之和 = 120+100+100+50+70+70+70+50；由 `CLASS_TOTAL_MAX` 推导）

    ★★ 班级为何用**共同上限**（而不再是“各班初始总分”）：
      用户拍板 Q3 的理由是“8 科满分和”—— 那意味着总分是**可长到满分水平**的量，
      因此三个班共用同一个天花板；各班差异体现在**初始值**（600/545/430）与涨幅速度上。
      ⚠️ 副作用（已确认并写进文档）：改之前“班级开局即天花板、总分只能降”，
         现在三个班开局都低于 630 → **总分可以涨了**。

    ★ 班级为何仍是**推导**而不是另存常量：见 `CLASS_TOTAL_MAX` 的注释（S8）。

    :raises KeyError: 品种代码不存在
    """
    meta = SYMBOLS[symbol]
    if meta["type"] == "subject":
        return meta["max_score"]
    return CLASS_TOTAL_MAX


def get_max_price(symbol: str) -> Decimal:
    """取品种的**价格上限**（分数上限 ÷ 10）—— 供文档与测试引用。

    ⚠️ 它只是「分数上限对应的价格」，**不是**价格引擎的封顶值：
      锚定式下价格 = 锚点 × (1+噪声)，因此上限价附近还会有微小噪声溢出
      （价格引擎自己的封顶是 MAX_PRICE，一个防御性的天文数字）。
    """
    return get_max_score(symbol) / PRICE_DIVISOR


def get_all_average_symbols() -> List[str]:
    """全部「有均分/总分」的品种 = 11 个（8 科 + 3 班）。

    科目看均分、班级看总分，两者是同一层概念（分数状态），
    因此需要“全部分数”的地方用本函数即可，不必自己拼两个列表。
    """
    return list(SYMBOLS.keys())


def get_soft_ceiling_ratio(symbol: str) -> Decimal:
    """取品种的**软化起点**（弹性天花板的起点比例）。

    有 per-symbol 覆盖就用它（班级 + 体育 = 0.99），否则用
    `DEFAULT_SOFT_CEILING_RATIO`（各科 = 0.90）。

    ★ 为什么要有这个函数，而不是让调用方自己 `.get(key, 0.90)`：
      默认值只应存在一处。散落的 `.get(..., 0.90)` 一旦将来改默认值，
      就会出现“有的地方 0.90、有的地方 0.95”这种**静默**的不一致（docs/09 S8）。

    :raises KeyError: 品种代码不存在
    """
    meta = SYMBOLS[symbol]
    value = meta.get("soft_ceiling_ratio")
    if value is None:
        return DEFAULT_SOFT_CEILING_RATIO
    return value


def soft_ceiling_overrides() -> Dict[str, Decimal]:
    """全部**显式覆盖**了软化起点的品种 → 比例（当前：3 个班级 + 体育，均为 0.99）。

    供桥接层（`app/services/score_config.py`）注入给引擎包用。
    返回的是**新字典**（调用方改它不会污染品种表）。
    """
    return {
        code: meta["soft_ceiling_ratio"]
        for code, meta in SYMBOLS.items()
        if "soft_ceiling_ratio" in meta
    }


def get_all_symbols() -> List[str]:
    """返回全部 11 个品种代码。

    顺序与 SYMBOLS 的声明顺序一致（8 科在前、3 班在后），
    字典在 Python 3.7+ 保证插入顺序，前端列表顺序因此是稳定的。
    """
    return list(SYMBOLS.keys())


# ===========================================================================
# 便捷查询（供新闻、前端、成就等模块使用，避免到处写 SYMBOLS[x]["name"]）
# ===========================================================================
def get_name(symbol: str) -> str:
    """取品种中文名，如 "MAT" → "数学"。"""
    return SYMBOLS[symbol]["name"]


def get_type(symbol: str) -> str:
    """取品种类型："subject" 或 "class"。"""
    return SYMBOLS[symbol]["type"]


def is_subject(symbol: str) -> bool:
    """是否为科目（8 科之一）。"""
    return SYMBOLS[symbol]["type"] == "subject"


def is_class(symbol: str) -> bool:
    """是否为班级（3 班之一）。班级现货/体育有分红，科目没有。"""
    return SYMBOLS[symbol]["type"] == "class"


# ===========================================================================
# 一致性自检
# ===========================================================================
def assert_symbol_table_consistent() -> None:
    """校验品种表自身的一致性，不一致就抛异常。

    检查四件事：
      1) 科目：**初始均分 ÷ 10 == initial_price**（改造前的措辞是
         「initial == 均分 ÷ 10」，两边等价；现在明确成“初始分数 → 初始价”
         这一方向，因为运行期的均分是**状态**，不再等于 initial × 10）
      2) 所有 initial > 0 且 sigma > 0，且初始均分/总分 > 0
      3) 科目 8 个、班级 3 个，合计 11 个品种
      4) ★ 分数上限（max_score）齐全且合理：科目必须有 max_score，
         且 max_score > 初始均分（否则开局就在天花板之上，一开服就要回落）
      5) ★ 软化起点的 per-symbol 覆盖合法（0 < ratio < 1，且 **高于初始占比**
         —— 否则开局就在软化区，会结构性下漂；见第 8 条注释）

    什么时候跑：模块导入时自动执行一次（见文件末尾），
    以及在 tests/test_engine.py 里显式调用。
    这样任何人改错品种表，服务会在启动瞬间失败，而不是等到行情崩了才发现。

    ★★ 为什么不再断言「当前均分 = 价格 × 10」：
      锚定式下价格是
          subject: 当前均分 ÷ 10 × (1 + 噪声)
          class  : 初始价 × (当前总分 ÷ 初始总分) × (1 + 噪声)
      它**有意**不等于当前分数（否则分数就变成价格的复读机，“分数不动”无从谈起）。
      能被静态钉住的只有**初始**那一点：初始均分 ÷ 10 == 初始价。
    """
    # 1) 合计数量
    if len(SYMBOLS) != 11:
        raise ValueError(f"品种数量应为 11，实际 {len(SYMBOLS)}")
    if len(SUBJECT_CODES) != 8:
        raise ValueError(f"科目数量应为 8，实际 {len(SUBJECT_CODES)}")
    if len(CLASS_CODES) != 3:
        raise ValueError(f"班级数量应为 3，实际 {len(CLASS_CODES)}")

    # 2) 正数校验
    for code, meta in SYMBOLS.items():
        if meta["initial"] <= 0:
            raise ValueError(f"{code} 初始价格必须为正，实际 {meta['initial']}")
        if meta["sigma"] <= 0:
            raise ValueError(f"{code} sigma 必须为正，实际 {meta['sigma']}")
        if meta["type"] not in ("subject", "class"):
            raise ValueError(f"{code} type 非法：{meta['type']}")
    for code, average in SUBJECT_AVERAGES.items():
        if average <= 0:
            raise ValueError(f"{code} 初始均分必须为正，实际 {average}")
    for code, total in CLASS_TOTALS.items():
        if total <= 0:
            raise ValueError(f"{code} 初始总分必须为正，实际 {total}")

    # 3) 科目：初始均分 ÷ 10 == 初始价
    for code in SUBJECT_CODES:
        average = SUBJECT_AVERAGES[code]
        expected = average / PRICE_DIVISOR
        actual = SYMBOLS[code]["initial"]
        # Decimal 比较是精确的（Decimal("8.10") == Decimal("8.1") 本身成立）
        if actual != expected:
            raise ValueError(
                f"{code} 初始价与初始均分不一致：初始均分 {average} ÷ 10 = {expected}，"
                f"但 initial = {actual}"
            )

    # 4) 科目均分表不得有多余/缺失的键
    if set(SUBJECT_AVERAGES) != set(SUBJECT_CODES):
        raise ValueError("SUBJECT_AVERAGES 与科目集合不一致")
    if set(CLASS_TOTALS) != set(CLASS_CODES):
        raise ValueError("CLASS_TOTALS 与班级集合不一致")

    # 5) ★ 分数上限（Q1/Q2）—— 导入期就把“缺上限 / 上限不合理”报出来
    #
    #   为什么必须在导入期检查：上限是**保护性**参数，它缺失或颠倒时的表现是
    #   “分数可以无限涨”（静默失效，没人会报错）。
    for code in SUBJECT_CODES:
        meta = SYMBOLS[code]
        if "max_score" not in meta:
            raise ValueError(f"{code} 缺少 max_score（Q1：各科上限 = 满分）")
        if meta["max_score"] <= 0:
            raise ValueError(f"{code} max_score 必须为正，实际 {meta['max_score']}")
        # ⚠️ 这条断言很容易被误认为是多余的 —— 它防的是“把满分写成比初始分还小”
        #    （例如语文写 80）：那样开局就在天花板上，**开服第一帧就要回落**，
        #    而且现象是“分数莫名下跌”，很难联想到这里。
        if meta["max_score"] <= SUBJECT_AVERAGES[code]:
            raise ValueError(
                f"{code} max_score({meta['max_score']}) 不得小于等于初始均分"
                f"({SUBJECT_AVERAGES[code]})：否则开局即超限"
            )
    for code in CLASS_CODES:
        # 班级上限 = 8 科满分之和（Q3），三班共用；不适用“开局即上限”那条。
        # ⚠️ 但初始总分**不得大于**上限 —— 否则开局就在天花板之上，
        #    服务一启动就要回落（与“语文满分写成 80”那类错误同源）。
        limit = get_max_score(code)
        if limit <= 0:
            raise ValueError(f"{code} 的上限必须为正，实际 {limit}")
        if CLASS_TOTALS[code] > limit:
            raise ValueError(
                f"{code} 初始总分({CLASS_TOTALS[code]}) 不得大于上限({limit})："
                "否则开局即超限"
            )

    # 6) ★ 班级上限必须等于 8 科满分之和（Q3 拍板里的那个 630）
    #   本断言是**自证**形式的：即使将来有人改了某一科满分，
    #   它也会确保 CLASS_TOTAL_MAX 跟着变（而不是静默地停在旧值）。
    expected_class_max = sum(
        (SYMBOLS[code]["max_score"] for code in SUBJECT_CODES), Decimal("0")
    )
    if CLASS_TOTAL_MAX != expected_class_max:
        raise ValueError(
            f"班级上限({CLASS_TOTAL_MAX}) 应等于 8 科满分之和({expected_class_max})"
        )

    # 7) ★ 平行班政治特化：加成后不得超过政治满分（否则“单科分 > 满分”）
    #   这里的“不超过”是由 min() 保证的，本断言防的是“加成写成负数 / 超过满分”这种改动。
    if PARALLEL_POLITICS_BONUS < 0:
        raise ValueError(f"平行班政治加成不得为负，实际 {PARALLEL_POLITICS_BONUS}")
    if parallel_politics_score(_politics_max_score()) != _politics_max_score():
        raise ValueError("平行班政治特化在政治满分处应恰好等于满分（封顶必须生效）")

    # 8) ★★ 软化起点的 per-symbol 覆盖（2026-10-16 拍板）——两道检查：
    #    ① 范围必须是 (0, 1) 开区间（=0 一分开涨就衰减；=1 永不衰减，两者都不是“软化”）；
    #    ② ★★ **必须高于该品种的初始占比**。
    #
    #    第 ② 条是本次线上问题的**直接护栏**：
    #      “初始分数 / 上限”若 ≥ 软化起点，则**开局就在软化区**，
    #      涨幅从第 0 秒起被衰减、而跌幅不设限 → 该品种会**长期结构性下漂**。
    #    实例（改动前）：CLS1 600/630 = 95.2% ≥ 0.90 → 36h 均值 −45.5 分。
    #    这类错误的共同特征是“**静默**”（不报错、不告警，只是数字缓慢滑走），
    #    因此必须在导入期拦住它（与本函数第 5 条“开局即超限”同一风格）。
    for code, meta in SYMBOLS.items():
        ratio = meta.get("soft_ceiling_ratio")
        if ratio is None:
            continue
        if not (Decimal("0") < ratio < Decimal("1")):
            raise ValueError(
                f"{code} 的 soft_ceiling_ratio 必须在 (0, 1) 之间，实际 {ratio}"
            )
        limit = get_max_score(code)
        initial_qty = SUBJECT_AVERAGES[code] if code in SUBJECT_AVERAGES else CLASS_TOTALS[code]
        initial_ratio = initial_qty / limit
        if initial_ratio >= ratio:
            raise ValueError(
                f"{code} 的软化起点({ratio}) 不得小于等于初始占比({initial_ratio:.4f})"
                f"：否则开局即落在软化区，涨幅会被长期衰减 → 该品种结构性下漂"
            )


# 模块导入即自检：品种表写错 → 启动直接失败，不留隐性 bug
assert_symbol_table_consistent()

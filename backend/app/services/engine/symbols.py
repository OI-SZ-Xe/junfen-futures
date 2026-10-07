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
    "SUBJECT_CODES",
    "CLASS_CODES",
    "get_sigma",
    "get_initial",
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
    "CHN": {"name": "语文", "initial": Decimal("8.00"), "type": "subject", "sigma": Decimal("0.0005")},
    "MAT": {"name": "数学", "initial": Decimal("8.10"), "type": "subject", "sigma": Decimal("0.0005")},
    "ENG": {"name": "英语", "initial": Decimal("8.50"), "type": "subject", "sigma": Decimal("0.0005")},
    "POL": {"name": "政治", "initial": Decimal("4.10"), "type": "subject", "sigma": Decimal("0.0005")},
    "HIS": {"name": "历史", "initial": Decimal("5.35"), "type": "subject", "sigma": Decimal("0.0005")},
    "PHY": {"name": "物理", "initial": Decimal("5.50"), "type": "subject", "sigma": Decimal("0.0005")},
    "CHE": {"name": "化学", "initial": Decimal("5.50"), "type": "subject", "sigma": Decimal("0.0005")},
    "PE":  {"name": "体育", "initial": Decimal("4.90"), "type": "subject", "sigma": Decimal("0.0001")},
    # ---------------- 3 个班级（type=class） ----------------
    "CLS1": {"name": "素养班", "initial": Decimal("50.00"), "type": "class", "sigma": Decimal("0.0002")},
    "CLS5": {"name": "平行班", "initial": Decimal("25.00"), "type": "class", "sigma": Decimal("0.0005")},
    "CLS8": {"name": "差班",   "initial": Decimal("10.00"), "type": "class", "sigma": Decimal("0.001")},
}

# 科目均分（文字版 5.1）。仅用于校验「价格 = 均分 ÷ 10」这条不变量，
# 以及给前端展示「隐含均分」。引擎本身不需要它。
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
# ⚠️ 仅作登记，当前没有参与任何计算 —— 班级价格的浮动公式尚未定义。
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

    :raises KeyError: 品种代码不存在
    """
    return SYMBOLS[symbol]["initial"]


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

    检查三件事：
      1) 科目：initial == 均分 ÷ 10（价格 = 均分 / 10 的不变量）
      2) 所有 initial > 0 且 sigma > 0
      3) 科目 8 个、班级 3 个，合计 11 个品种

    什么时候跑：模块导入时自动执行一次（见文件末尾），
    以及在 tests/test_engine.py 里显式调用。
    这样任何人改错品种表，服务会在启动瞬间失败，而不是等到行情崩了才发现。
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

    # 3) 科目价格 = 均分 ÷ 10
    for code in SUBJECT_CODES:
        average = SUBJECT_AVERAGES[code]
        expected = average / PRICE_DIVISOR
        actual = SYMBOLS[code]["initial"]
        # Decimal 比较是精确的，但均分÷10 可能出现 8.100000 这类尾零差异，
        # 用归一化比较（Decimal("8.10") == Decimal("8.1") 本身就成立，无需额外处理）
        if actual != expected:
            raise ValueError(
                f"{code} 价格与均分不一致：均分 {average} ÷ 10 = {expected}，但 initial = {actual}"
            )

    # 4) 科目均分表不得有多余/缺失的键
    if set(SUBJECT_AVERAGES) != set(SUBJECT_CODES):
        raise ValueError("SUBJECT_AVERAGES 与科目集合不一致")
    if set(CLASS_TOTALS) != set(CLASS_CODES):
        raise ValueError("CLASS_TOTALS 与班级集合不一致")


# 模块导入即自检：品种表写错 → 启动直接失败，不留隐性 bug
assert_symbol_table_consistent()

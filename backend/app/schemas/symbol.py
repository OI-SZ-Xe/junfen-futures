# 文件路径: backend/app/schemas/symbol.py
# 用途: 品种（8 科目 + 3 班级）的响应模型。
#
# 设计说明
# ------------------------------------------------------------------
# 【本接口为什么存在：消灭前端的「第二份品种表」】
#   品种定义（代码 / 中文名 / 初始价 / 波动率 / 类别）原本只存在于
#   services/engine/symbols.py 的 SYMBOLS 常量里 —— 它是价格引擎的内存常量，
#   **不落库、也没有接口**。行情快照只会推送「代码 → 价格」，不给中文名与 sigma。
#   于是前端必须自带一份品种表才能把 "MAT" 显示成「数学」，形成了两份真源：
#   后端改了品种（新增科目、改初始价），前端不会知道，表现为
#   「前端显示 8.10，后端实际从 8.20 开始」这种静默不一致。
#   GET /api/symbols 就是为消除它而加的（前端启动拉取并缓存，本地表降级为兜底）。
#
# 【字段为什么只有这些（A33 已撤销，见下）】
#   只暴露「前端真正需要、且确实属于品种定义」的东西：
#     code / name / type / initial / sigma + **current_average / current_total**。
#
#   ★★ 改造前这里写着「刻意不返回 SUBJECT_AVERAGES（可由 initial × 10 推出）」
#      —— 那是**错的**（或至少只在“分数是常量”这个前提下成立）：
#      initial × 10 推出的是**开局均分**，而当前均分要经历考试才会变。
#      于是前端只能永远显示 81（用户本轮报的就是这个）。
#      现在改为由后端直接下发当前值（单一真源），前端不再自己推。
#      → 详见 docs/08 的 A33（已撤销）与 A215。
#
#   CLASS_TOTALS（班级平均总分）也从“仅登记备查”升为正牌字段 ——
#     因为班级价格现在真的按它比例浮动（Q4 / P1 已落定）。
#
# 【sigma 用 Number 而不是 Money】
#   两者序列化行为相同（Decimal → JSON 数字），只有语义不同：
#   sigma 是波动率，不是金额，前端不应对它做货币格式化。

from __future__ import annotations

from typing import List, Literal, Optional

from pydantic import Field

from app.schemas.common import Number, OrmModel

__all__ = ["SymbolType", "SymbolOut", "SymbolListResponse"]

# 品种类型：科目（8 个）/ 班级（3 个）。
# 取值与 engine/symbols.py 里 SYMBOLS[*]["type"] 的字符串**完全一致**，
# 用 Literal 而不是自定义 Enum：引擎侧就是普通字符串，加 Enum 会引入无谓的转换，
# 而且 Literal 能让 FastAPI 自动为 ?type= 生成校验（非法值直接 422）。
SymbolType = Literal["subject", "class"]


class SymbolOut(OrmModel):
    """单个品种的定义 + **当前分数**。

    ★★ 【A33 已撤销：分数系统改造 2026-10-12】
      改造前本模型只有 5 个字段，并**刻意不返回**均分/总分，理由是
      「均分可由 initial × 10 推出，而运行期分数是常量」。
      这个理由现在已经不成立（也从来不完全成立）：
        · 分数成了**状态**（考试时会变），initial × 10 推出的永远只是**开局分**；
        · 前端因此永远显示 81（本轮需求要修的就是这个）。
      因此新增两个字段，并**下发当前值**而不是让前端推：
        · current_average —— 科目当前均分（班级为 null）
        · current_total   —— 班级当前平均总分（科目为 null）
      ⚠️ 两个字段互斥且**都用 Optional**：不用“一个字段两种含义”是因为
        均分（80）与总分（600）量纲不同，合并后前端无法判断该怎么格式化。
    """

    code: str = Field(description="品种代码，如 CHN / MAT / CLS1 / PE")
    name: str = Field(description="中文名，如「数学」")
    type: SymbolType = Field(description="类型：subject 科目 / class 班级")
    initial: Number = Field(description="初始价格（新频道、新引擎的起算价）")
    sigma: Number = Field(
        description="收益率标准差，如 0.0005 表示 0.05%。"
                    "注意实际价格波动 = price × sigma。"
    )
    current_average: Optional[Number] = Field(
        default=None,
        description=(
            "★ 科目**当前均分**（考试后会变）；班级为 null。"
            "价格围绕 current_average ÷ 10 波动（锚定式）。"
        ),
    )
    current_total: Optional[Number] = Field(
        default=None,
        description=(
            "★ 班级**当前平均总分**（考试后会变）；科目为 null。"
            "班级价格 = initial × (current_total ÷ 初始总分)。"
        ),
    )


class SymbolListResponse(OrmModel):
    """品种列表响应。

    与项目里其它列表接口保持一致用对象包一层（而不是裸数组）：
    这样将来要加 `total` 之外的元信息（如 updated_at、是否来自缓存）时
    不必改变响应形状，前端也不用改解析代码。
    """

    symbols: List[SymbolOut] = Field(
        default_factory=list,
        description="品种列表，顺序为「8 个科目在前，3 个班级在后」（与引擎声明顺序一致）",
    )
    total: int = Field(description="本次返回的品种数量")
    type: Optional[SymbolType] = Field(
        default=None,
        description="回显本次的类型筛选条件；未筛选为 null",
    )

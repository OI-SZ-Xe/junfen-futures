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
# 【字段为什么只有 5 个】
#   只暴露「前端真正需要、且确实属于品种定义」的东西：code / name / type /
#   initial / sigma。**刻意不返回**下面这些：
#     · SUBJECT_AVERAGES（科目均分）—— 可由 initial × 10 推出（P1 的换算约定）
#     · CLASS_TOTALS（班级平均总分）—— 它**不是价格**，当前也不参与任何运算
#       （engine/symbols.py 明确写着「仅作登记备查」），且「班级价格如何跟随总分浮动」
#       这条规则（待确认项 P1）尚未裁定。等 P1 有结论时再加字段，
#       避免现在就把一个未定概念固化成接口契约。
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
    """单个品种的定义。"""

    code: str = Field(description="品种代码，如 CHN / MAT / CLS1 / PE")
    name: str = Field(description="中文名，如「数学」")
    type: SymbolType = Field(description="类型：subject 科目 / class 班级")
    initial: Number = Field(description="初始价格（新频道、新引擎的起算价）")
    sigma: Number = Field(
        description="收益率标准差，如 0.0005 表示 0.05%。"
                    "注意实际价格波动 = price × sigma。"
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

# 文件路径: backend/app/schemas/common.py
# 用途: 响应体的公共基础设施 —— 金额序列化、ORM 基类、分页、通用消息体。
#
# 设计说明
# ------------------------------------------------------------------
# 【为什么必须自定义金额序列化（关键）】
#   pydantic v2 默认把 Decimal 序列化为**字符串**：
#       Decimal("8.1000")  →  "8.1000"
#   而本系统前端（ECharts / Lightweight Charts）需要的是 JSON 数字，
#   字符串会导致前端图表拿到 "8.1000" 后无法直接参与运算。
#   因此在 common 里统一声明 Money / Ratio 两个带序列化器的注解类型：
#       Money = Decimal → JSON float（金额，固定 4 位小数语义）
#       Ratio = Decimal | None → JSON float | null（比率，无穷大转 null）
#   注意：这**只影响输出**。入参仍然是 Decimal，保留了精确解析能力
#   （前端传 "8.1" 字符串或 8.1 数字都能正确解析为 Decimal("8.1")）。
#
# 【为什么无穷大要转 null】
#   保证金率在没有持仓时是 Decimal("Infinity")，而 Infinity 不是合法 JSON，
#   json.dumps 会直接抛错。统一转成 null，前端把 null 理解为「无持仓 / 安全」。

from __future__ import annotations

from decimal import Decimal
from typing import Annotated, Any, Generic, List, Optional, TypeVar

from pydantic import BaseModel, ConfigDict, Field, PlainSerializer

__all__ = [
    "Money",
    "Number",
    "Ratio",
    "OptionalMoney",
    "OrmModel",
    "MessageResponse",
    "PageMeta",
    "Paginated",
    "Page",
    "page_meta",
    "to_decimal",
]

# ===========================================================================
# 注解类型
# ===========================================================================
def _json_money(value: Decimal) -> float:
    """金额 → JSON 数字（保留 Decimal 的 4 位精度后转 float）。"""
    return float(value)


def _json_ratio(value: Optional[Decimal]) -> Optional[float]:
    """比率 → JSON 数字；无穷大 / NaN 统一转 null（不是合法 JSON）。"""
    if value is None:
        return None
    if value.is_infinite() or value.is_nan():
        return None
    return float(value)


# 金额：Decimal → float
Money = Annotated[Decimal, PlainSerializer(_json_money, return_type=float, when_used="json")]

# 普通数值：Decimal → float。
# 与 Money 的**区别只在语义**（序列化行为完全相同）：
#   Money  用于金额/价格（有「元/币」含义，前端会加千分位与 2 位小数）
#   Number 用于其它数值（波动率 sigma、比率、计数等），
#          前端不对它做货币格式化。
# 为什么需要它：这类字段以前只能被迫用 Money（语义错误，会误导后来人
# 以为它是金额）或写成 float（丢掉 Decimal 的精确解析能力）。
Number = Annotated[Decimal, PlainSerializer(_json_money, return_type=float, when_used="json")]

# 可空金额
OptionalMoney = Annotated[
    Optional[Decimal], PlainSerializer(lambda v: None if v is None else float(v), return_type=Optional[float], when_used="json")
]

# 比率（可能为无穷大）：Decimal | None → float | None
Ratio = Annotated[Optional[Decimal], PlainSerializer(_json_ratio, return_type=Optional[float], when_used="json")]


# ===========================================================================
# ORM 基类
# ===========================================================================
class OrmModel(BaseModel):
    """所有「从 ORM 对象转换而来」的响应模型基类。

    from_attributes=True 允许 BaseModel.model_validate(orm_obj) 直接读取属性，
    不必手写 from_orm 模板。
    """

    model_config = ConfigDict(from_attributes=True)


# ===========================================================================
# 通用消息体
# ===========================================================================
class MessageResponse(BaseModel):
    """无实体内容的操作结果（如登出、撤单）。"""

    code: str = Field(default="OK", description="结果码，OK 表示成功")
    message: str = Field(description="人类可读的结果说明")


# ===========================================================================
# 分页
# ===========================================================================
class PageMeta(BaseModel):
    """分页元信息。"""

    total: int = Field(description="符合条件的记录总数")
    limit: int = Field(description="本次返回的最大条数")
    offset: int = Field(description="本次跳过的条数")
    has_more: bool = Field(description="是否还有下一页")


def page_meta(total: int, limit: int, offset: int) -> PageMeta:
    """构造分页元信息（has_more 由 total 与 offset+limit 比较得出）。

    注意：offset 可能被外部传成负数（参数校验已拦截，这里再兜一次），
    否则 has_more 会算错。
    """
    safe_offset = max(offset, 0)
    return PageMeta(
        total=total,
        limit=limit,
        offset=safe_offset,
        has_more=safe_offset + limit < total,
    )


T = TypeVar("T")


class Paginated(BaseModel, Generic[T]):
    """通用分页响应体：{"items": [...], "meta": {...}}。"""

    items: List[T]
    meta: PageMeta


# 便捷别名：Page[PositionOut] 这种写法比 Paginated[PositionOut] 更贴近接口文档
Page = Paginated


# ===========================================================================
# 工具
# ===========================================================================
def to_decimal(value: Any) -> Decimal:
    """把任意数值安全地转成 Decimal（供 schema 内部计算使用）。

    走 str 中转，避免 float 二进制误差（Decimal(0.1) ≠ Decimal("0.1")）。
    """
    if isinstance(value, Decimal):
        return value
    if isinstance(value, float):
        return Decimal(str(value))
    return Decimal(str(value))

# 文件路径: backend/app/api/symbols.py
# 用途: 品种路由 —— GET /api/symbols 返回全部 11 个品种（8 科目 + 3 班级）。
#
# 设计说明
# ------------------------------------------------------------------
# 【为什么是公开接口（不挂认证依赖）】
#   品种表是**静态配置**（价格引擎的内存常量），不含任何用户数据，
#   也不随登录状态变化。前端在**登录页之前**就要用它显示品种名，
#   若要求认证，则「未登录 → 拿不到品种 → 登录页显示不了品种」自相矛盾。
#   因此不加 CurrentUser / OptionalUser（不解析令牌，零数据库访问）。
#   这一点与 api/leaderboard.py 的 OptionalUser 不同：那边要看「我是谁」来
#   标注名次，这里完全不需要知道调用者是谁。
#
# 【数据来源：只读 engine.symbols 的查询函数，不复制任何数值】
#   全部字段都通过 get_* 取值，本文件**不写死**任何一个价格或 sigma。
#   好处：engine/symbols.py 是唯一真源，改品种只需改那一处；
#   且 engine 模块导入时会跑 assert_symbol_table_consistent()
#   （校验「科目价格 = 均分÷10」等不变量），写错会在启动瞬间失败，
#   不会等到前端显示异常才发现。
#
# 【为什么用 get_type 逐个判断，而不是直接读 SYMBOLS 字典的键】
#   直接访问 meta["type"] 会把「引擎内部的字典结构」变成接口层的依赖 ——
#   哪天引擎把 SYMBOLS 改成 list[SymbolMeta]，api 层就要跟着改，
#   而 get_type() 是引擎**对外承诺**的查询函数（设计文档 7.2 要求），
#   结构变化由引擎侧消化。这层封装是有意为之，不是多此一举。

from __future__ import annotations

import logging
from typing import List, Optional

from fastapi import APIRouter, Query

from app.schemas.symbol import SymbolListResponse, SymbolOut, SymbolType
from app.services import market
from app.services.engine.symbols import (
    get_all_symbols,
    get_initial,
    get_name,
    get_sigma,
    get_type,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/symbols", tags=["品种"])


def _to_symbol_out(code: str) -> SymbolOut:
    """把品种代码转成响应模型（逐字段走 engine 的查询函数）。

    ★★ 当前分数（均分/总分）从 **market 的分数镜像**读，而不是 engine 常量：
      · 镜子由引擎驱动（tasks/tick_task 每帧把引擎的分数投影进去）；
      · 镜像为空（未跑过调度器 / 未恢复）时自动回退到初始值 ——
        于是**行为与改造前逐字一致**，不会因为“还没开始”就报错或给 null。
      · 为什么不直接拿引擎实例：本接口是**公开且无状态**的（见文件头），
        引入 get_mode_a_engine() 会让“读品种表”变成“启动一个行情引擎”。
    """
    is_subject = get_type(code) == "subject"
    return SymbolOut(
        code=code,
        name=get_name(code),
        # 引擎返回的是普通字符串，此处收窄为 Literal 类型。
        # 若引擎里出现第三种 type（比如 "index"），这里会抛 ValidationError，
        # 属于「宁可启动/请求失败，也不要悄悄返回一个前端不认识的类别」。
        type=get_type(code),  # type: ignore[arg-type]
        initial=get_initial(code),
        sigma=get_sigma(code),
        # 科目给均分、班级给总分（互斥，另一个为 None）
        current_average=market.get_average(code) if is_subject else None,
        current_total=None if is_subject else market.get_class_total(code),
    )


@router.get(
    "",
    response_model=SymbolListResponse,
    summary="品种列表",
    description=(
        "返回全部品种定义（8 科目 + 3 班级）与**当前分数**。**公开接口，无需认证。**\n\n"
        "前端启动时拉取并缓存，用于把行情里的品种代码显示为中文名、"
        "按科目/班级分组，以及展示**当前均分 / 当前总分**与波动率。\n\n"
        "★ `current_average`（科目均分）与 `current_total`（班级总分）是**当前值**，"
        "考试后会变；实时更新则看 WebSocket 的 `tick.averages`（同一份数据）。\n\n"
        "顺序固定为「8 个科目在前，3 个班级在后」（与引擎声明顺序一致），"
        "前端可以据此直接渲染列表，无需再排序。"
    ),
)
async def list_symbols(
    type: Optional[SymbolType] = Query(
        default=None,
        alias="type",
        description="按类型筛选：subject 只看科目 / class 只看班级；不传则返回全部 11 个",
    ),
) -> SymbolListResponse:
    """品种列表。

    :param type: 可选的类型筛选。非法取值（如 ?type=foo）由 FastAPI
                 依据 Literal 类型自动返回 422，本函数不必自己校验。
    """
    # 保持引擎的声明顺序：8 个科目在前、3 个班级在后。
    # 用列表推导过滤而不是 set 运算，正是为了**不破坏顺序**。
    codes: List[str] = [code for code in get_all_symbols() if type is None or get_type(code) == type]

    symbols = [_to_symbol_out(code) for code in codes]

    logger.debug("返回品种列表：%s 个（筛选=%s）", len(symbols), type or "无")

    return SymbolListResponse(symbols=symbols, total=len(symbols), type=type)


__all__ = ["router", "list_symbols"]

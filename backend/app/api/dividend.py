# 文件路径: backend/app/api/dividend.py
# 用途: 分红面板接口 —— 分红规则 / 我的分红明细 / 下次分红倒计时。
#
# 设计说明
# ------------------------------------------------------------------
# 【为什么需要这个接口（第 6 例「数据在写、只缺出口」）】
#   分红在 services/dividend.py 里的实现是完整的（比例、间隔、亏损者出资、
#   系统补足、审计日志全都写了），但**玩家没有任何方式读到自己的分红**：
#     · 它**不进结算单**（Settlement）—— 前端按需求写的「从结算单推导」永远是 0
#     · 审计日志只有超管后台能看（GET /api/admin/logs）
#   也就是说：钱到账了、记录也写了，但玩家看不到「我这次收了多少 / 被扣了多少」，
#   而扣款是设计规则的一部分（盈利者收分红、亏损者出资金）——
#   玩家看到余额变动却找不到原因，会以为是系统乱扣。
#
# 【数据源与口径（两处数据来自完全不同的地方）】
#   1) 「我收了多少」 → AuditLog(action="dividend", user_id=me).detail
#      ⚠️ 键名必须与 services/dividend.py 的写入点**逐个核对**：
#         {scope, symbols, received, deducted, total_dividend, system_covered, ts}
#         这是 docs/09 S5 的教训：按接口响应猜键名会静默显示为空。
#   2) 「下次什么时候发」 → tasks/dividend_task.dividend_schedule_snapshot()
#      ⚠️ **不能**用审计日志推算：本期无人持有时 distribute_dividend
#         直接返回、**不写任何日志**，于是「最近一条日志的时间」会越来越旧，
#         倒计时会显示成一个巨大的负数或干脆失效。
#
# 【权限：必须登录】
#   与 /api/market/klines（公开行情）不同，本接口读的是**你的账户数据**
#   （收了多少、被扣了多少），因此必须带令牌（401）。
#
# 【只读】
#   整个模块没有任何写操作：分红由调度器发放（tasks/dividend_task），
#   玩家不能手动触发。这一点在接口说明里写清楚，避免前端去找「领分红」按钮。

from __future__ import annotations

import logging
from decimal import Decimal
from typing import Any, Dict, List

from fastapi import APIRouter
from sqlalchemy import func, select

from app.api.deps import CurrentUser, DbSession
from app.models.audit import AuditLog
from app.schemas.dividend import (
    DividendMineOut,
    DividendRecordOut,
    DividendRuleOut,
    DividendScheduleOut,
    DividendStatusResponse,
    OfflinePenaltyOut,
)
from app.services.dividend import (
    SCOPE_CLASS,
    SCOPE_PE,
    DIVIDEND_SYMBOLS,
    dividend_interval_s,
    dividend_rate,
)
from app.services.engine.symbols import get_name
from app.services.offline_income import offline_penalty_rule
from app.services.position import money
from app.tasks.dividend_task import dividend_schedule_snapshot

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/dividend", tags=["分红"])

#: 审计日志里分红动作的标识（与 services/dividend.py 的写入处一致）
_DIVIDEND_ACTION = "dividend"

#: 「最近记录」最多返回多少条
_RECENT_LIMIT = 20


# ===========================================================================
# 规则表
# ===========================================================================
def _scope_of(symbol: str) -> str:
    """该品种属于哪个调度分组（class / pe）。"""
    if symbol in SCOPE_PE:
        return "pe"
    if symbol in SCOPE_CLASS:
        return "class"
    # 理论到不了这里（DIVIDEND_SYMBOLS 就等于两个分组的并集）。
    # 真到了说明有人加了分红品种但忘了归组 —— 返回 unknown 比抛异常安全，
    # 但会记一条警告，便于发现。
    logger.warning("分红品种 %s 不属于任何调度分组", symbol)
    return "unknown"


def _build_rules() -> List[DividendRuleOut]:
    """构造规则表。

    ★ 比例/间隔一律走 `dividend_rate()` / `dividend_interval_s()`，
      **不读模块级 DIVIDEND_RULES 的数值** —— 后者只是「键集与默认值」的真源，
      真正生效的值会被环境变量覆盖（见 services/dividend.py 的 _configured_rules）。
      若这里直接读 DIVIDEND_RULES，改配置后接口显示的还是旧数字，
      而实际发放用的是新数字 —— 玩家看到的规则与真实行为不一致。
    """
    rules: List[DividendRuleOut] = []
    for symbol in DIVIDEND_SYMBOLS:
        rules.append(
            DividendRuleOut(
                symbol=symbol,
                name=get_name(symbol),
                rate=float(dividend_rate(symbol)),
                interval_s=int(dividend_interval_s(symbol)),
                scope=_scope_of(symbol),
            )
        )
    return rules


# ===========================================================================
# 我的分红明细
# ===========================================================================
def _to_decimal(value: Any) -> Decimal:
    """把审计日志里的数字安全转成 Decimal。

    审计日志的 detail 是 JSON（`Dict[str, Any]`），写进去的是 float
    （见 services/dividend.py：`float(received)`）。
    因此这里必须经 **str** 转换：`Decimal(0.1)` 会得到 0.1000000000000000055…，
    而 `Decimal(str(0.1))` 得到干净的 0.1。
    金额累加必须走这一步，否则一堆小数加下来会冒出尾差。
    """
    if value is None:
        return Decimal("0")
    if isinstance(value, Decimal):
        return value
    try:
        return Decimal(str(value))
    except (TypeError, ValueError, ArithmeticError):
        return Decimal("0")


async def _load_mine(session: DbSession, user_id: int) -> DividendMineOut:
    """从审计日志汇总当前用户的分红记录。

    ⚠️ 汇总（累计收到/被扣/条数）针对**全部**记录，只有 `recent` 受条数限制 ——
       否则每翻一页「累计」都会变，看起来像 bug（与 /api/positions/settlements 同一考虑）。
    """
    conditions = [
        AuditLog.action == _DIVIDEND_ACTION,
        AuditLog.user_id == user_id,
    ]

    # ---- 汇总（一次聚合，不把全部记录捞进内存）----
    totals = (
        await session.execute(
            select(
                func.count(AuditLog.id),
                func.max(AuditLog.created_at),
            ).where(*conditions)
        )
    ).one()
    record_count = int(totals[0] or 0)
    last_at = totals[1]

    # ---- 累计金额：detail 是 JSON，无法在 SQL 里跨方言聚合，
    #      因此取回来再在 Python 里加。
    #      ⚠️ 这是本项目唯一一处「把多行 JSON 取回内存求和」的地方。
    #         数据量受限于「该用户的分红次数」（每 5 分钟最多 1 条，
    #         一场游戏几小时也就几十条），因此可接受。
    #         若将来要按班级/年级长期运营，应改为在写审计日志时
    #         同步维护 users 表上的累计字段。
    rows = (
        await session.execute(
            select(AuditLog.detail, AuditLog.created_at)
            .where(*conditions)
            .order_by(AuditLog.id.desc())
        )
    ).all()

    received_total = Decimal("0")
    deducted_total = Decimal("0")
    recent: List[DividendRecordOut] = []

    for index, row in enumerate(rows):
        detail: Dict[str, Any] = row[0] or {}
        received = _to_decimal(detail.get("received"))
        deducted = _to_decimal(detail.get("deducted"))
        received_total += received
        deducted_total += deducted

        if index < _RECENT_LIMIT:
            raw_symbols = detail.get("symbols")
            symbols = [str(item) for item in raw_symbols] if isinstance(raw_symbols, list) else []
            recent.append(
                DividendRecordOut(
                    received=money(received),
                    deducted=money(deducted),
                    symbols=symbols,
                    scope=str(detail.get("scope") or ""),
                    created_at=row[1],
                )
            )

    return DividendMineOut(
        received_total=money(received_total),
        deducted_total=money(deducted_total),
        net_total=money(received_total - deducted_total),
        record_count=record_count,
        last_at=last_at,
        recent=recent,
    )


# ===========================================================================
# 接口
# ===========================================================================
@router.get(
    "/status",
    response_model=DividendStatusResponse,
    summary="分红状态",
    description=(
        "返回分红规则、**我的**分红明细（累计收到/被扣/最近记录）与下次分红倒计时。\n\n"
        "**数据来源（两处不同）**：\n"
        "· 我的分红 → 审计日志（分红**不进结算单**，所以不能从结算单推导）\n"
        "· 倒计时   → 调度器的内存计时基准（不能用日志推算：无人持有时不写日志）\n\n"
        "**只读**：分红由调度器每 5 分钟自动发放，玩家不能手动触发。"
    ),
)
async def dividend_status(user: CurrentUser, session: DbSession) -> DividendStatusResponse:
    """分红状态（需登录）。

    返回三块：
      · rules    规则表（4 个品种 + 当前生效的比例与间隔）
      · mine     我的分红汇总与最近记录
      · schedule 调度状态与「距下次还有多少秒」
    """
    mine = await _load_mine(session, user.id)
    snapshot = dividend_schedule_snapshot()

    schedule = DividendScheduleOut(
        initialized=bool(snapshot.get("initialized")),
        class_interval_s=int(snapshot.get("class_interval_s") or 0),
        pe_interval_s=int(snapshot.get("pe_interval_s") or 0),
        class_next_in_seconds=snapshot.get("class_next_in_seconds"),
        pe_next_in_seconds=snapshot.get("pe_next_in_seconds"),
        # 恒为 true，理由见 schemas/dividend.py 的说明
        estimated=True,
    )

    return DividendStatusResponse(
        rules=_build_rules(),
        mine=mine,
        schedule=schedule,
        dividend_symbols=list(DIVIDEND_SYMBOLS),
        # ★ 挂机惩罚规则：数值与文案都来自 services/offline_income（**单一真源**），
        #   这里只负责搬运。不要在 API 层重新读配置拼一份 —— 那就是两套口径了。
        offline_penalty=OfflinePenaltyOut(**offline_penalty_rule()),
    )


__all__ = ["router"]

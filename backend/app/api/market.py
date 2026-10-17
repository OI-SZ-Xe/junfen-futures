# 文件路径: backend/app/api/market.py
# 用途: 行情路由 ——
#         GET /api/market/klines    K 线（Lightweight Charts 格式）
#         GET /api/market/schedule  下一次事件触发时刻（前端倒计时用）
#
# 设计说明
# ------------------------------------------------------------------
# 【为什么这个文件是本步补的「缺口」】
#   services/market.py 的 K 线实现一直是完整的（tick 写 Redis、读取时聚合、
#   还有专门的 to_lightweight_bars() 转换函数），但**没有任何 HTTP 出口**，
#   那个转换函数也就一直没有调用方。结果：前端拿不到历史 K 线，
#   K 线图只能从当前时刻开始慢慢攒 —— 1 日周期几乎永远是空白的。
#   本文件只做「取数 + 转换 + 返回」，不含任何业务逻辑。
#
# 【为什么不挂认证（与 /api/symbols 同一策略）】
#   读的是**只读的市场行情**，不含任何用户数据；行情本身是公开的
#   （Mode A 全局频道对所有人一致），前端在登录前后都可能需要渲染图表。
#   另一面：这个接口会被频繁调用（切周期、切品种），不挂认证可以**完全避开数据库**
#   （认证依赖要查 users 表），响应更快、也不会给熔断中的数据库添压。
#   ⚠️ 如果你的产品判断是「行情必须登录才能看」（毕竟 WS 端点要求鉴权），
#      把下面的 `user: OptionalUser` 加上并去掉那行注释即可 —— 一处改动。
#
# 【为什么不在前端聚合长周期】
#   后端已经用同一套 aggregate_bars 把 5m/15m/1h/1d 聚合好了（且经过单测）。
#   若前端也聚一遍，两边算法一旦有细微差别（比如桶对齐方式），
#   会出现「同一时刻 5 分钟图显示的收盘价与 1 分钟图对不上」这类诡异现象。
#   前端只做一件事：把**当前未收线的那根**用实时 tick 打补丁（见 useKLine）。

from __future__ import annotations

import logging

from fastapi import APIRouter, Query

from app.schemas.market import EventScheduleResponse, KlineListResponse, KlinePeriod
from app.services.market import (
    DEFAULT_KLINE_LIMIT,
    KLINE_BASE_PERIOD,
    MAX_KLINE_LIMIT,
    get_kline,
    to_lightweight_bars,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/market", tags=["行情"])


@router.get(
    "/klines",
    response_model=KlineListResponse,
    summary="K 线数据",
    description=(
        "返回指定品种的 K 线，按时间升序，**最后一个元素是尚未收线的当前 K 线**。\n\n"
        "**公开接口，无需认证。**\n\n"
        "· 数据格式直接是 TradingView Lightweight Charts 所需的形状，"
        "且 `time` 是**秒级 UTC**（该库的 UTCTimestamp 要求），"
        "与本系统其它地方的毫秒不同 —— 前端不要再乘 1000。\n"
        "· 长周期（5m/15m/1h/1d）由服务端从基础周期 1m **现场聚合**；"
        "前端不要自己聚合，否则两边算法可能不一致。\n"
        "· Redis 不可用时返回空数组（不是 5xx），前端应显示为空图并稍后重试。\n\n"
        "⚠️ 保留上限：服务端每个品种每个周期最多保留 1500 根**基础** 1m K 线"
        "（约 25 小时）。因此聚合出的 1d 周期最多只有 2 根 —— 这是保留策略的结果，"
        "不是 bug；要更长的 1 日历史需要另存日线（尚未做）。"
    ),
)
async def list_klines(
    symbol: str = Query(..., max_length=16, description="品种代码，如 MAT / CLS1"),
    period: KlinePeriod = Query(default="1m", description="K 线周期；默认基础周期 1m"),
    limit: int = Query(
        default=DEFAULT_KLINE_LIMIT,
        ge=1,
        le=MAX_KLINE_LIMIT,
        description=f"返回根数上限；默认 {DEFAULT_KLINE_LIMIT}，最大 {MAX_KLINE_LIMIT}",
    ),
) -> KlineListResponse:
    """K 线数据。

    :param symbol: 品种代码。未知品种由服务层的 _require_symbol 抛
                   SymbolNotFoundError → 全局处理器映射为 404。
    :param period: 周期。非法值由 FastAPI 依据 Literal 自动返回 422（本函数不必校验）。
    :param limit:  根数上限。
    """
    # get_kline 已保证：升序、Decimal、跳过损坏数据、Redis 挂了返回 []
    bars = await get_kline(symbol, period, limit)

    # 转成 Lightweight Charts 格式（time 在这里从毫秒变秒，价格转 float）。
    # ★ 这一步是**唯一**的格式转换点：API 层不再做二次加工，
    #   这样「前端拿到的形状」与「服务层单测覆盖的形状」始终是同一个函数产出的。
    lightweight_bars = to_lightweight_bars(bars)

    logger.debug(
        "返回 K 线：symbol=%s period=%s limit=%s → %s 根（基础周期 %s）",
        symbol,
        period,
        limit,
        len(lightweight_bars),
        KLINE_BASE_PERIOD,
    )

    return KlineListResponse(
        symbol=symbol,
        period=period,
        bars=lightweight_bars,
        total=len(lightweight_bars),
    )


@router.get(
    "/schedule",
    response_model=EventScheduleResponse,
    summary="下一次事件触发时刻",
    description=(
        "返回 4 种「按间隔触发」事件（小测 / 月考 / 期末 / 适应性）的**下一次触发时刻**，\n"
        "单位是 **epoch 毫秒**（前端用 `Date.now()` 直接相减就是剩余时间）。\n\n"
        "**公开接口，无需认证**（与 /api/market/klines 同一策略：只读的公开行情元数据，\n"
        "且不查数据库 —— 前端可能在登录前就需要渲染倒计时）。\n\n"
        "· **不含 `black_swan`**：黑天鹅是“每 600s 掷 1% 骰子”，给出倒计时等于"
        "把它变成可预判事件，玩法会变味。\n"
        "· 值已**对齐到事件检查的节拍**（当前 60s）：因此倒计时归零那一刻，"
        "就是事件真正发生的时刻（而不是“再等最多 60s”）。\n"
        "· 事件触发后服务端会通过 WebSocket 推一条 `schedule_update`，前端不必轮询。\n\n"
        "⚠️ 只适用于 **Mode A（大厅）**。Mode B / C 频道的事件是导演手动触发的，"
        "没有“下一次时刻”这个概念，因此频道页不展示倒计时。"
    ),
)
async def get_event_schedule() -> EventScheduleResponse:
    """下一次事件触发时刻（4 种，不含黑天鹅）。

    ★ 为何**延迟导入** event_task：
      它会在模块顶层反向 import `tasks/scheduler.py`（见 `_scheduler_wake_interval_s`
      的说明），而 scheduler 又在顶层 import event_task —— 在**导入期**拉这条链
      会形成循环导入（本项目在 ws/__init__.py 上已经踩过一次）。
      在函数内导入时两个模块都已加载完毕，没有任何风险。
    """
    from app.tasks import event_task

    schedule = event_task.get_schedule()
    return EventScheduleResponse(**schedule)


__all__ = ["router", "list_klines", "get_event_schedule"]

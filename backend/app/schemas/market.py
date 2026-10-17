# 文件路径: backend/app/schemas/market.py
# 用途: 行情（K 线）响应模型。
#
# 设计说明
# ------------------------------------------------------------------
# 【本接口为什么存在：后端有 K 线服务却没有出口】
#   services/market.py 里 K 线的实现是**完整的**：
#     · append_tick_to_kline() 在 tick 热路径上把每个 tick 写进 Redis 的 1m K 线
#     · get_kline() 读基础周期并按需现场聚合成 5m/15m/1h/1d
#     · to_lightweight_bars() 专门负责转成 TradingView Lightweight Charts 的格式
#   但最后那个函数的**调用方一个都没有**（只有它自己的定义与 __all__ 导出），
#   也没有任何 /api/market/* 路由 —— 也就是说：数据一直在写、转换函数也写好了，
#   缺的只有「把数据发出去」这一层。没有它，前端 K 线图加载后拿不到任何历史，
#   只能从当前时刻开始慢慢攒，1 日周期几乎永远只有 1~2 根（见下方「保留上限」）。
#
# 【time 是「秒」，不是「毫秒」——这条必须记牢】
#   Lightweight Charts 的 UTCTimestamp 单位是**秒**。
#   而本系统其它地方（ticks 表、WS 消息信封、引擎 now_ms）**一律用毫秒**。
#   因此这里是全系统唯一的「秒」边界，转换在 services/market.to_lightweight_bars()
#   里完成（`int(bar["t"]) // 1000`）。前端如果按毫秒理解 time，
#   图表会画到 5 万年后 —— 这是最容易埋、最难查的一类单位错误，故在字段上写明。
#
# 【为什么价格字段是 float 而不是项目的 Number/Decimal 注解】
#   项目约定是「Decimal → JSON 数字」（schemas/common 的 Money / Number）。
#   但这里的数据**在服务层就已经是 float 了**（to_lightweight_bars 专门为图表
#   转成数字，因为 canvas 只能吃 number）。若在这里声明 Decimal，
#   pydantic 会做一次 float → Decimal → float 的无意义往返，
#   还给人「这些值是精确 Decimal」的错觉。直接声明 float 最诚实。

from __future__ import annotations

from typing import List, Literal

from pydantic import Field

from app.schemas.common import OrmModel
from app.services.market import KLINE_BASE_PERIOD

__all__ = [
    "KlinePeriod",
    "KlineBarOut",
    "KlineListResponse",
    "EventScheduleResponse",
]

#: 允许的 K 线周期。
#: 取值**必须**与 services/market.KLINE_PERIODS 的键完全一致。
#: 用 Literal 而不是自定义 Enum：非法周期由 FastAPI 自动返回 422
#: （与 /api/symbols 的 ?type= 同一策略），不必在函数体里自己校验 ValueError。
#: ⚠️ 两份清单的漂移由 tests/test_api_market.py 的
#:    test_period_literal_matches_service 断言拦住（后端加了新周期却忘了改这里 → 测试失败）。
KlinePeriod = Literal["1m", "5m", "15m", "30m", "1h", "4h", "1d"]


class KlineBarOut(OrmModel):
    """单根 K 线（Lightweight Charts 数据格式）。"""

    time: int = Field(
        description="K 线时间桶起点，**秒**级 UTC（Lightweight Charts 的 UTCTimestamp 要求）。"
        "注意与本系统其它地方的毫秒不同。"
    )
    open: float = Field(description="开盘价（该桶第一个 tick 的价格）")
    high: float = Field(description="最高价")
    low: float = Field(description="最低价")
    close: float = Field(description="收盘价（该桶最后一个 tick 的价格）")


class KlineListResponse(OrmModel):
    """K 线列表响应。

    与项目其它列表接口一致用对象包一层（见 /api/symbols 的 A34 裁定）。
    """

    symbol: str = Field(description="品种代码")
    period: KlinePeriod = Field(description="实际返回的周期")
    bars: List[KlineBarOut] = Field(
        default_factory=list,
        description="按时间**升序**排列；最后一个元素是尚未收线的当前 K 线。"
        "Redis 不可用时为空数组（不是错误）。",
    )
    total: int = Field(description="本次返回的根数")
    base_period: str = Field(
        default=KLINE_BASE_PERIOD,
        description="服务端落库的基础周期。长周期是由它**现场聚合**出来的"
        "（前端不需要自己聚合，也不应自己聚合 —— 否则两边算法不一致，图形必然对不上）。",
    )


class EventScheduleResponse(OrmModel):
    """下一次事件触发时刻（GET /api/market/schedule）。

    ★ 四个字段就是 `tasks.event_task.SCHEDULE_EVENT_TYPES`，**刻意没有 black_swan**：
      黑天鹅是“每 600s 掷 1% 骰子”，给出倒计时等于把它变成可预判事件。

    ★ 单位是 **epoch 毫秒**（与引擎 now_ms、WS 信封 timestamp、ticks 表同一口径）。
      前端用 `Date.now()` 直接相减即可。
      ⚠️ 不要把它当成「秒」：本项目唯一用秒的地方是 K 线的 bar.time
         （那是 Lightweight Charts 的要求，见 KlineBarOut）。两者很容易搞混。

    ★ 这是**预计**触发时刻：已对齐到事件检查的节拍（当前 60s），
      因此正常情况下倒计时归零那一刻就是事件真正发生的时刻。
      若调度器迟到（misfire），它就早于真实触发 —— 前端会在归零后显示“即将触发”。
    """

    quiz: int = Field(description="小测的下一次触发时刻（epoch 毫秒）")
    monthly: int = Field(description="月考的下一次触发时刻（epoch 毫秒）")
    final: int = Field(description="期末的下一次触发时刻（epoch 毫秒）")
    adaptive: int = Field(description="适应性考试的下一次触发时刻（epoch 毫秒）")

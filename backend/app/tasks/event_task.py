# 文件路径: backend/app/tasks/event_task.py
# 用途: 事件调度任务 —— 每分钟检查一次「到点的事件」，按冲突规则裁决，
#       施加到 Mode A 引擎，生成新闻，并把 channel_events / news 落库。
#
# 设计说明（文字版 5.3 事件 / 5.4 冲突规则 / 设计文档 7.3~7.7）
# ------------------------------------------------------------------
# 【各事件间隔】（P10：由 core/config.py 提供，键集对齐 engine.EVENT_INTERVALS_S）
#   —— 本文件不重写数字，只做「配置 → 事件类型」的映射（见 _configured_intervals）
#   小测 quiz      150s（2.5 分钟）
#   月考 monthly   450s（7.5 分钟）
#   期末 final     900s（15 分钟）
#   适应性 adaptive 1800s（30 分钟）
#   黑天鹅 black_swan：每 600s 掷一次骰子，1% 概率；触发后 3600s 冷却
#
# 【为什么本任务每分钟才跑一次，却能保证 150s 的小测准时】
#   任务用「上次触发时间 + 间隔 ≤ 现在」判断是否到点，
#   因此 60s 的检查周期只会让触发时刻最多晚 60s，不会漏触发。
#   代价是精度只有分钟级；若需要更准，把调度间隔调到 10s 即可（判断逻辑不变）。
#
# 【冲突裁决】（文字版 5.4，决策 #5）
#   小测 + 月考 → 不出月考；期末/适应性覆盖月考；黑天鹅最强；
#   期末 + 适应性 → **适应性优先**。
#   全部交给 engine.events.resolve_conflicts()，本文件不自己实现优先级。
#
# 【本文件补的一处「可追溯性」】
#   引擎的 trigger_event(magnitude=None) 会在内部抽一个随机幅度，但**抽完就丢了**，
#   无法知道本次事件到底跌了多少。因此这里改为：
#       先 random_magnitude() 抽定幅度 → 同时传给 generate_event() 与 trigger_event()
#   这样落库的 magnitude 就是真实施加的幅度，事后可复盘。
#   分布完全不变（用的是同一个抽样函数）。

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Dict, List, Optional, Tuple

from app.core.config import get_settings
from app.core.database import session_scope
from app.core.db_guard import run_db_task
from app.models.base import EventType
from app.models.event import ChannelEvent
from app.models.news import NEWS_KIND_SIGNAL, News
from app.services import broadcast, market
from app.services.engine import (
    EVENT_INTERVALS_S,
    EVENT_LABELS,
    event_symbol_count,
    generate_event,
    generate_news,
    get_all_symbols,
    now_ms,
    random_magnitude,
    resolve_conflicts,
    roll_black_swan,
)
from app.tasks.tick_task import get_mode_a_engine

logger = logging.getLogger(__name__)

__all__ = [
    "EventOutcome",
    "run_event_check",
    "reset_event_state",
]

# 黑天鹅在 intervals 表之外单独处理（它是「按概率」而非「按间隔」触发）
_BLACK_SWAN = "black_swan"

# “间隔小于唤醒周期”的告警只打一次（进程级标记）。
# 为什么必须限一次：这是配置问题，不是运行时故障 ——
# 每 60 秒刷一行的日志会把真正的问题洗掉（本项目在其他模块也用了同样的「一次性告警」做法）。
_small_interval_warned: bool = False


# ===========================================================================
# 配置 → 事件间隔（P10）
# ===========================================================================
def _scheduler_wake_interval_s() -> int:
    """调度器的唤醒周期（秒）。

    ⚠️ 必须**延迟导入**，不能在模块顶层 import：
       tasks/scheduler.py 在顶层 `from app.tasks.event_task import run_event_check`，
       若这里在顶层反向 import scheduler，就形成循环导入
       （本项目在 ws/__init__.py 上已经踩过一次同类问题）。
       放到函数内导入即可 —— 调用时两个模块都已加载完毕。
    """
    from app.tasks.scheduler import EVENT_CHECK_INTERVAL_S

    return EVENT_CHECK_INTERVAL_S


def _configured_intervals() -> Dict[str, int]:
    """从 settings 组装「事件类型 → 间隔秒数」表。

    设计要点（docs/08 的 A25/A26）：
      · **键集**以 engine.EVENT_INTERVALS_S 为真源（那是引擎的结构定义，也是默认值）
      · **数值**从 core/config.py 读，因此可用环境变量调
      · 两边键集做逐键比对：以后在引擎里加了新事件类型却忘加配置，
        会立刻在这里报错，而不是默默永不触发（那种 bug 极难发现）
      · 每次调用都重读 get_settings()（进程级缓存，开销可忽略），
        这样测试里 reset_settings_cache() 后能立即生效
    """
    global _small_interval_warned

    settings = get_settings()

    intervals: Dict[str, int] = {
        "quiz": int(settings.QUIZ_INTERVAL_S),
        "monthly": int(settings.MONTHLY_INTERVAL_S),
        "final": int(settings.FINAL_INTERVAL_S),
        "adaptive": int(settings.ADAPTIVE_INTERVAL_S),
    }

    # ---- 结构自检：键集必须与引擎声明完全一致 ----
    if set(intervals) != set(EVENT_INTERVALS_S):
        missing = set(EVENT_INTERVALS_S) - set(intervals)
        extra = set(intervals) - set(EVENT_INTERVALS_S)
        raise RuntimeError(
            f"事件间隔配置与引擎声明不同步：缺配置 {sorted(missing)}，多配置 {sorted(extra)}"
        )

    # ---- 时效告警：间隔 < 唤醒周期 → 事件会晩触发（但不会漏）----
    # 不报错是因为「晩几分钟」在玩法上可接受，且报错会让整个进程起不来、
    # 代价远大于收益。但它一定是配置写错了，所以必须醒目地提示一次。
    smallest = min(intervals.values())
    wake_interval = _scheduler_wake_interval_s()
    if smallest < wake_interval and not _small_interval_warned:
        _small_interval_warned = True
        logger.warning(
            "事件间隔配置偏小：最小间隔 %ss 小于调度器唤醒周期 %ss，"
            "事件不会漏触发，但最坏会晩 %ss 才生效。"
            "若需准时，请把 QUIZ_INTERVAL_S 等调大，或同步调小 scheduler 的唤醒周期",
            smallest,
            wake_interval,
            wake_interval,
        )

    return intervals


# ===========================================================================
# 调度状态
# ===========================================================================
@dataclass
class _EventState:
    """事件调度器内部状态（进程级单例）。"""

    ready: bool = False                      # 是否已完成首次初始化
    last_fire: Dict[str, int] = field(default_factory=dict)   # 事件类型 -> 上次触发时间(ms)
    last_black_swan_check: int = 0           # 上次掷黑天鹅骰子的时间(ms)
    last_black_swan_trigger: Optional[int] = None  # 上次黑天鹅真正触发的时刻(ms)，None = 从未


_state = _EventState()


def reset_event_state() -> None:
    """重置调度状态（测试用、或频道/服务器重启后重新开始计时）。"""
    global _state, _small_interval_warned
    _state = _EventState()
    # 一次性告警标记也要重置：否则「第一个用例触发了告警」会导致
    # 「后续断言 caplog 的用例收不到告警」—— 这类失败完全不指向真因
    # （conftest 里已有针对其它一次性告警的同类夹具）。
    _small_interval_warned = False


# ===========================================================================
# 结果对象
# ===========================================================================
@dataclass
class EventOutcome:
    """一次事件触发的完整结果。"""

    event_type: str
    label: str
    symbols: List[str]
    magnitude: Decimal
    directions: Dict[str, int]
    news: List[Dict[str, Any]] = field(default_factory=list)
    superseded: List[str] = field(default_factory=list)  # 被冲突规则覆盖掉的事件
    ts: int = 0

    def as_dict(self) -> Dict[str, Any]:
        return {
            "event_type": self.event_type,
            "label": self.label,
            "symbols": list(self.symbols),
            "magnitude": float(self.magnitude),
            "directions": dict(self.directions),
            "news_count": len(self.news),
            "news": [
                {"content": item.get("content"), "symbol": item.get("symbol"), "source": item.get("source")}
                for item in self.news
            ],
            "superseded": list(self.superseded),
            "ts": self.ts,
        }


# ===========================================================================
# 触发判定
# ===========================================================================
def _collect_due_events(now: int) -> Tuple[List[str], int, Optional[int]]:
    """收集本次到点的事件。

    :return: (到点事件列表, 本次的黑天鹅检查时刻, 新的黑天鹅触发时刻)
    """
    due: List[str] = []

    # P10：间隔从配置读（每次重新组装，因此改配置后下一轮即生效）
    intervals = _configured_intervals()

    # ---- 1) 按固定间隔的事件 ----
    for event_type, interval_s in intervals.items():
        last = _state.last_fire.get(event_type)
        if last is None:
            continue  # 首次运行由调用方统一初始化，避免启动瞬间齐发
        if now - last >= interval_s * 1000:
            due.append(event_type)

    # ---- 2) 黑天鹅：每 600s（可配）掷一次 1%（可配）的骰子，冷却期内最多一次 ----
    settings = get_settings()
    check_at = _state.last_black_swan_check
    new_trigger = _state.last_black_swan_trigger

    if now - check_at >= int(settings.BLACKSWAN_CHECK_INTERVAL_S) * 1000:
        check_at = now
        # 概率与冷却通过入参注入（引擎包不读配置，见 engine/events.py 说明）
        if roll_black_swan(
            _state.last_black_swan_trigger,
            now,
            prob=float(settings.BLACKSWAN_PROB),
            cooldown_s=int(settings.BLACKSWAN_COOLDOWN_S),
        ):
            due.append(_BLACK_SWAN)
            new_trigger = now

    return due, check_at, new_trigger


# ===========================================================================
# 主入口
# ===========================================================================
async def run_event_check() -> Optional[EventOutcome]:
    """检查并触发事件（由调度器每分钟调用一次）。

    :return: 本次触发了事件 → EventOutcome；未触发 → None

    本函数**永不抛异常**：任何失败都会被捕获并记录，让调度器继续运行。
    """
    try:
        return await _run_event_check()
    except Exception as exc:  # noqa: BLE001
        logger.exception("事件调度失败: %s", exc)
        return None


async def _run_event_check() -> Optional[EventOutcome]:
    now = now_ms()

    # ---- 0) 首次运行：把各事件的「上次触发时间」对齐到现在 ----
    # 否则启动瞬间 now - 0 会远超所有间隔，导致小测/月考/期末/适应性同时齐发。
    if not _state.ready:
        # 先把「本次生效的间隔表」取一份，用它初始化「上次触发时间」。
        # 若直接用引擎默认值初始化，配置里的事件类型一旦与默认值不同，
        # 就会出现「某些事件没有初始时间→永远不到点」。
        intervals = _configured_intervals()
        _state.last_fire = {event_type: now for event_type in intervals}
        _state.last_black_swan_check = now
        _state.last_black_swan_trigger = None
        _state.ready = True
        logger.info(
            "事件调度已初始化，各事件将于各自间隔后首次触发（间隔配置：%s）", intervals
        )
        return None

    # ---- 1) 收集到点事件 ----
    due, check_at, new_trigger = _collect_due_events(now)
    _state.last_black_swan_check = check_at

    if not due:
        return None

    # ---- 2) 冲突裁决（文字版 5.4 / 决策 #5）----
    winner, superseded = resolve_conflicts(due)
    if winner is None:
        return None

    # 到点的事件全部「消耗掉」：无论是否被覆盖，都从本轮起重新计时，
    # 否则被覆盖的事件会在下一个 60s 检查里再次到点，反复触发。
    for event_type in due:
        if event_type in EVENT_INTERVALS_S:
            _state.last_fire[event_type] = now
    if new_trigger is not None:
        _state.last_black_swan_trigger = new_trigger

    # ---- 3) 抽取幅度并生成事件 ----
    magnitude = random_magnitude(winner)
    generated = generate_event(winner, get_all_symbols(), magnitude=magnitude)

    # ---- 4) 施加到引擎（Mode A 全局行情）----
    engine = get_mode_a_engine()
    engine.trigger_event(winner, generated.symbols, magnitude=magnitude)

    # 方向：把引擎记录的方向规范化为 +1 / -1（供新闻选多空模板）
    directions: Dict[str, int] = {
        symbol: (1 if value > 0 else -1)
        for symbol, value in engine.last_event_directions.items()
    }

    # ---- 5) 立刻发布行情，让事件在下一帧 tick（≤500ms）前就可见 ----
    prices = engine.snapshot()
    await market.publish_tick(prices, ts=now, event_tag=winner)

    # ---- 6) 生成新闻（不暴露数字，只给方向与来源）----
    news_items = generate_news(generated.symbols, winner, directions=directions, ts=now)

    # ---- 7) 落库：channel_events + news ----
    await _persist_event(winner, generated.symbols, magnitude, news_items, now, superseded)

    # ---- 8) 广播（真正的 WebSocket 推送：事件描述 + 逐条新闻）----
    # 经 services.broadcast：内部已吞掉异常，推送失败不会影响事件本身已施加到引擎。
    await broadcast.broadcast_event(
        event_type=winner,
        symbols=list(generated.symbols),
        magnitude=magnitude,
        description=(
            f"{EVENT_LABELS.get(winner, winner)}：影响 {len(generated.symbols)} 个品种"
        ),
        ts=now,
    )
    await broadcast.broadcast_news(news_items, ts=now)

    return EventOutcome(
        event_type=winner,
        label=EVENT_LABELS.get(winner, winner),
        symbols=list(generated.symbols),
        magnitude=Decimal(str(magnitude)),
        directions=directions,
        news=news_items,
        superseded=list(superseded),
        ts=now,
    )


# ===========================================================================
# 落库
# ===========================================================================
async def _persist_event(
    event_type: str,
    symbols: List[str],
    magnitude: float,
    news_items: List[Dict[str, Any]],
    ts: int,
    superseded: List[str],
) -> None:
    """把事件与新闻写入数据库（DB 不可用时静默跳过）。

    · channel_id = None：Mode A 是全局行情，不属于任何频道
       （导演在 Mode B/C 手动触发的事件才带 channel_id，属频道模块）
    · symbols 存 JSONB 数组；magnitude 存实际施加的幅度（见文件头说明）

    经 run_db_task 保护：DB 不可用时 2s 内返回并熔断，
    事件本身仍然会施加到价格引擎（价格不受 DB 影响）。
    """

    async def _job() -> None:
        async with session_scope() as session:
            session.add(
                ChannelEvent(
                    channel_id=None,
                    event_type=EventType(event_type),
                    symbols=list(symbols),
                    magnitude=Decimal(str(magnitude)),
                    description=(
                        f"{EVENT_LABELS.get(event_type, event_type)}："
                        f"影响 {event_symbol_count(event_type, len(symbols))} 个品种"
                        + (f"（{'、'.join(superseded)} 被冲突规则覆盖）" if superseded else "")
                    ),
                    ts=int(ts),
                )
            )

            for item in news_items:
                session.add(
                    News(
                        channel_id=None,
                        content=str(item.get("content", "")),
                        symbol=item.get("symbol"),
                        source=item.get("source", "event"),
                        # 分级由 generate_news 按事件类型给出（本轮新增）；
                        # 缺失时跟广播层一样补 'signal'（安全侧，见 news_kind 说明）
                        kind=str(item.get("kind") or NEWS_KIND_SIGNAL),
                        ts=int(item.get("ts") or ts),
                    )
                )

    await run_db_task(_job, label="event.persist", fallback=None)


def _log_broadcast(
    event_type: str,
    symbols: List[str],
    magnitude: float,
    directions: Dict[str, int],
    news_items: List[Dict[str, Any]],
) -> None:
    """【已废弃】旧的事件广播占位。

    已由 _run_event_check 里的 broadcast.broadcast_event / broadcast_news 取代。
    保留仅为兼容旧引用。
    """
    arrow = "、".join(f"{symbol}{'↑' if value > 0 else '↓'}" for symbol, value in directions.items())
    logger.info(
        "[广播占位] 事件触发 %s（%s）幅度 %.4f | %s | 新闻 %d 条：%s",
        EVENT_LABELS.get(event_type, event_type),
        event_type,
        magnitude,
        arrow,
        len(news_items),
        news_items[0].get("content") if news_items else "-",
    )

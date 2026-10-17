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
from typing import Any, Dict, Final, List, Optional, Sequence, Tuple

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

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
    EVENT_TYPES,
    SYMBOLS,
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
    "ManualTrigger",
    "MAX_MANUAL_MAGNITUDE",
    "SCHEDULE_EVENT_TYPES",
    "get_schedule",
    "run_event_check",
    "trigger_event_now",
    "verify_event_persisted",
    "reset_event_state",
]

# 黑天鹅在 intervals 表之外单独处理（它是「按概率」而非「按间隔」触发）
_BLACK_SWAN = "black_swan"

#: 对外暴露「下一次触发时刻」的 4 种事件 —— **刻意不含 black_swan**。
#:
#: 为什么不能给黑天鹅倒计时：它是「每 600s 掷一次 1% 的骰子」而不是「按间隔到点」，
#: 一旦把期望时刻告诉前端，一个纯随机事件就变成了可预判的确定性事件 ——
#: 玩法性质完全变了（而且 "平均 16 小时一次" 这种数字对玩家毫无意义）。
#:
#: 顺序就是前端展示顺序（小测 / 月考 / 期末 / 适应）。
#: ⚠️ 它是 EVENT_INTERVALS_S 的**子集**，不是另一份真源：
#:    `get_schedule()` 的间隔值全部从 `_configured_intervals()` 取。
SCHEDULE_EVENT_TYPES: Final[Tuple[str, ...]] = ("quiz", "monthly", "final", "adaptive")

# 手动触发的幅度上限（绝对值）。
# ★ 为什么必须有上限：`ModeAEngine.trigger_event` 的乘数是 `1 + 方向×幅度`，
#   幅度 > 1 时乘数为负（引擎会兜底 clamp 到 0.01，即价格几乎归零）。
#   那种情况下「一次手滑把 0.3 打成 3」会把全场玩家的账户一起打爆，
#   而操作者只是想测弹窗。因此这里硬性拒绝，报错里写清「0.03 = 3%」。
#   （这是**输入校验**，不是新规则 —— 事件幅度分布本身仍由 engine.events 决定。）
MAX_MANUAL_MAGNITUDE: float = 1.0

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
# 下一次事件时刻（前端「倒计时」的数据源）
# ===========================================================================
def _check_interval_s() -> int:
    """事件检查的唤醒周期（秒）。

    与 `_scheduler_wake_interval_s()` 同一个值，单独包一层只是为了**可读性**：
    在 `_next_fire_at` 的语境里它叫“节拍”，在告警里叫“唤醒周期”。

    ⚠️ 同样必须**延迟导入**（见 _scheduler_wake_interval_s 的说明）。
    """
    return _scheduler_wake_interval_s()


def _next_fire_at(last_fire_ms: int, interval_s: int, check_interval_s: int) -> int:
    """按「事件检查节拍」对齐的下一次触发时刻（epoch 毫秒）。

    ★★ 为什么不直接返回 `last_fire + interval`（需求原文给的最简公式）★★

      本任务**不是「到点即触发」**：它由调度器每 `check_interval_s`（当前 60s）
      唤醒一次，醒来才发现“已经超时了”。所以真实触发时刻是
      **`last_fire + interval` 之后的第一个节拍点**：

          小测    间隔 150s → 第 3 个节拍（180s）
          月考    间隔 450s → 第 8 个节拍（480s）
          期末    间隔 900s → 第 15 个节拍（900s，刚好整除）
          适应性  间隔 1800s → 第 30 个节拍（1800s，刚好整除）

      若返回 `last_fire + interval`，小测的倒计时会在 **00:00 停 30 秒**
      （“即将触发”挂半分钟，比不显示更让人怀疑坏掉了）；
      对齐到节拍后，**倒计时归零的那一刻就是它真正触发的时刻**。

    ⚠️ 前提：`last_fire` 必须落在调度器的节拍网格上 —— 这一点是成立的，
       因为它就是 `_run_event_check()` 里的 `now_ms()`，而该函数**只由调度器调用**
       （手动触发不写 `_state`，见 `trigger_event_now` 的说明）。
       若某次任务迟到（misfire / 上一轮跑太久），预测会偏早 →
       前端在归零后显示“即将触发”，属**预期降级**，不会显示错误的数字。

    :param last_fire_ms:    上一次触发时刻（毫秒）；未初始化时由调用方传“现在”
    :param interval_s:      该事件的配置间隔（秒）
    :param check_interval_s: 事件检查的节拍（秒）
    """
    interval = max(1, int(interval_s))
    beat = max(1, int(check_interval_s))
    beats_needed = -(-interval // beat)  # 向上取整（整数写法，不用 math.ceil 免引入依赖）
    return int(last_fire_ms) + beats_needed * beat * 1000


def get_schedule(now: Optional[int] = None) -> Dict[str, int]:
    """返回 4 种「按间隔触发」事件的下一次触发时刻（epoch 毫秒）。

    :param now: 仅测试用；None 取当前时间
    :return: `{"quiz": ms, "monthly": ms, "final": ms, "adaptive": ms}`

    ★ 本函数**只读，不改任何调度状态**。这一条是硬约束：
      · 它是前端每次进页面 / WS 重连都会拉的高频接口；
      · 若在这里顺便初始化 `_state`，那么“刷新一下网页”就等于
        把整局的第一次事件往后推 —— 调度器自己的初始化分支再也不会执行
        （等价于玩家刷新页面就能重置计时器，且**没有任何报错**）。

    ★ 尚未初始化时（进程刚起来、调度器还没跑第一轮）：按「从现在起算整个间隔」
      返回。这**不是猜**：`_run_event_check()` 的首次运行正是把 `last_fire`
      对齐到那一刻，所以两者本就是同一个值（最多差一个唤醒周期）。
    """
    moment = int(now) if now is not None else now_ms()
    intervals = _configured_intervals()
    check_s = _check_interval_s()

    schedule: Dict[str, int] = {}
    for event_type in SCHEDULE_EVENT_TYPES:
        base = _state.last_fire.get(event_type)
        # 未初始化 → 以“现在”为基准（见 docstring 最后一段）
        schedule[event_type] = _next_fire_at(
            moment if base is None else int(base),
            int(intervals[event_type]),
            check_s,
        )
    return schedule


async def _broadcast_schedule(event_type: str) -> int:
    """事件触发后，把**新一轮**的「下一次时刻」推给大厅（Mode A）。

    :param event_type: 刚刚触发的那个事件（用于跳过黑天鹅）
    :return: 入队成功的连接数

    ★ 黑天鹅**跳过**：它不改变任何“按间隔”事件的计时
      （`_state.last_fire` 里本来就没有它），推一条完全相同的值
      只会让前端做一次无意义的刷新。
    ★ 广播失败不得影响事件本身 —— 经 services.broadcast 已吞掉异常。
    """
    if event_type == _BLACK_SWAN:
        return 0
    return await broadcast.broadcast_schedule(get_schedule())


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
    # ---- 广播结果（本轮新增）----
    # ★ 为什么放进 EventOutcome：手动触发必须能回答“到底发给了几个连接”。
    #   现场最常见的失败就是「命令成功了，但没人在线 → 前端什么都没弹」——
    #   若只返回“触发成功”，操作者会去查前端代码，而真因是 0 个连接。
    #   ⚠️ “入队成功”不等于“客户端已收到”（真正的发送在各连接的 writer 任务里）。
    delivered_events: int = 0
    delivered_news: int = 0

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
            "delivered_events": self.delivered_events,
            "delivered_news": self.delivered_news,
        }


# ===========================================================================
# 手动触发参数与校验
# ===========================================================================
@dataclass(frozen=True)
class ManualTrigger:
    """一次**手动触发**的参数（脚本 / 超管接口用）。

    ⚠️ 为什么不用「直接调 run_event_check」：那条路是**按时间到点**驱动的，
       要让它触发某个指定事件，得去篡改 `_state.last_fire` 这种调度内部状态，
       既易出错（会把下一次自然事件的计时打乱），也不是它存在的目的。
       把「要触发什么」做成显式参数后，调度路径与手动路径可以共用同一份
       第 3~8 步实现（见 `_run_event_check`）。

    字段语义：
      event_type  必填。quiz / monthly / final / adaptive / black_swan
      symbols     选填。**候选品种池**（不是“最终名单”）：
                  事件影响几个品种仍由引擎规则决定
                  （小测 1~2 个、月考 2~4 个、期末/适应性 = 全池、黑天鹅 1~全部）。
                  传 `["MAT","PHY"]` + `final` → 全池就是这两个；
                  传 `["MAT","PHY"]` + `quiz` → 仍会从中**随机抽 1~2 个**
                  （这是设计文档 7.6 的规则，脚本不另造一套）。
                  不传 → 全部 11 个品种。
      magnitude   选填。指定幅度（如 0.03 = 3%）；不传则按**概率分布随机抽取**。
                  ⚠️ **符号会被忽略**：方向在引擎里是「每个品种独立随机取正负」
                     （设计文档 7.3 原文 `direction = random.choice([-1, 1])`），
                     因此传 -0.03 与 +0.03 效果相同。要看实际方向请读
                     `EventOutcome.directions`。
      ts          选填。本次事件的时间戳（epoch 毫秒）；不传取当前时间。
                  同一批落库（channel_events / news）与广播都用它。
    """

    event_type: str
    symbols: Optional[List[str]] = None
    magnitude: Optional[float] = None
    ts: Optional[int] = None

    def validate(self) -> str:
        """校验参数并返回确定的事件类型；非法直接抛 **ValueError**。

        ★ 刻意**不**做“容错式修正”（如未知品种静默丢弃、幅度越界静默夹取）：
          手动触发是运维/拍摄动作，参数写错必须立刻看到错误 ——
          否则会得到「命令成功了，但屏幕上什么都没发生」这种最难查的结果。

        ★ 做成**公开方法**而不是模块级私有函数：调用方不止调度任务，
          还有 `POST /api/admin/events/trigger` 与 `scripts/trigger_exam.py`。
          脚本的 `--dry-run` 需要先把参数验一遍再连数据库；
          若验证逻辑只在私有函数里，脚本就只能再写一份 —— 两份规则必然分叉。

        :raises ValueError: 事件类型非法 / 幅度越界 / 品种代码不存在
        """
        if self.event_type not in EVENT_TYPES:
            raise ValueError(
                f"未知事件类型 {self.event_type!r}，可选：{', '.join(EVENT_TYPES)}"
            )

        if self.magnitude is not None:
            value = abs(float(self.magnitude))
            # 0 也要拒绝：它在引擎里等于「乘数 1」= 什么都没发生，但流程会走完
            # （落库 + 广播 + 新闻），于是屏幕上会弹一个“幅度 0%”的事件 ——
            # 看起来像 bug，实际是参数错。宁可直接报错。
            if not (0 < value <= MAX_MANUAL_MAGNITUDE):
                raise ValueError(
                    f"幅度必须在 (0, {MAX_MANUAL_MAGNITUDE}] 之间（0.03 表示 3%），"
                    f"收到 {self.magnitude!r}"
                )

        if self.symbols:
            unknown = [item for item in self.symbols if item not in SYMBOLS]
            if unknown:
                raise ValueError(
                    f"未知品种代码：{', '.join(unknown)}；"
                    f"可选：{', '.join(get_all_symbols())}"
                )

        return self.event_type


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
    ⚠️ 手动触发请用 `trigger_event_now()` —— 那条路**故意**把异常向上抛，
       否则运维/拍摄时只能看到“什么都没发生”。
    """
    try:
        return await _run_event_check()
    except Exception as exc:  # noqa: BLE001
        logger.exception("事件调度失败: %s", exc)
        return None


async def trigger_event_now(
    event_type: str,
    *,
    symbols: Optional[Sequence[str]] = None,
    magnitude: Optional[float] = None,
    ts: Optional[int] = None,
) -> EventOutcome:
    """**手动触发**一次事件：走与自动事件完全相同的 8 步链路。

    调用方：
      · `POST /api/admin/events/trigger`（超级导演）—— 在 **web 进程内**执行，
        因此广播能真正到达浏览器（见 scripts/trigger_exam.py 的进程隔离说明）
      · `scripts/trigger_exam.py`（Railway Shell / 本地调试）

    :param event_type: quiz / monthly / final / adaptive / black_swan
    :param symbols:    候选品种池（None = 全部 11 个）；最终影响几个由引擎规则决定
    :param magnitude:  指定幅度（0.03 = 3%）；None = 按概率分布随机。**符号会被忽略**
    :param ts:         事件时间戳（epoch 毫秒）；None = 当前时间
    :return: EventOutcome（含实际幅度、逐品种方向、新闻与落库/广播所需的一切）
    :raises ValueError: 参数非法（事件类型 / 幅度 / 品种代码）

    与 `run_event_check()` 的区别就一条：**不吞异常**。
    """
    outcome = await _run_event_check(
        manual=ManualTrigger(
            event_type=event_type,
            symbols=list(symbols) if symbols else None,
            magnitude=magnitude,
            ts=ts,
        )
    )
    if outcome is None:
        # 手动通道没有 return None 的分支，走到这里说明代码被改坏了。
        # 显式报错（而不是让调用方拿到 None 再猜）—— 这类“不可能”的守卫
        # 是让将来重构立刻暴露问题的代价最低的方式。
        raise RuntimeError("手动触发了事件但没有结果：_run_event_check 的手动分支被破坏")
    return outcome


async def _run_event_check(*, manual: Optional[ManualTrigger] = None) -> Optional[EventOutcome]:
    """事件触发的**唯一实现**；`manual` 非空时走手动触发通道。

    两条通道只在「谁决定触发、幅度从哪来、影响哪些品种」上不同：
      · 调度（manual=None）：按间隔到点 → 冲突裁决 → 按分布抽幅度 → 全部品种池
      · 手动（manual 非空）：直接指定 → **跳过**冲突裁决 → 幅度可指定 → 品种池可指定

    ★★ 从第 3 步起（生成 → 施加引擎 → 发布行情 → 生成新闻 → 落库 → 广播）
       两条通道**共用同一份代码**。这一点很关键：
       手动触发（`POST /api/admin/events/trigger` 与 `scripts/trigger_exam.py`）
       因此**不可能**出现「自动事件会落库/广播、手动事件只发了条 WS」这种偏差 ——
       那正是这类测试脚本最常见的失效方式（屏幕上弹了，但库里没记录）。

    ★ 手动通道**不动**调度状态（`_state`）：因此用它做测试不会推迟
      下一次自然事件（否则“试一下期末”会静默改变整局的节奏）。

    :return: 触发成功 → EventOutcome；调度路径未到点 → None
    :raises ValueError: 仅手动通道：事件类型 / 幅度 / 品种非法（由 ManualTrigger.validate 抛出）
    """
    if manual is not None:
        # ---- 手动通道：确定事件、品种池、时间戳（不碰调度状态）----
        now = int(manual.ts) if manual.ts is not None else now_ms()
        winner = manual.validate()
        superseded: List[str] = []
        # 候选池：给了就只在这个范围里选，否则全部品种（默认行为与自动触发一致）
        symbol_pool: Sequence[str] = (
            list(manual.symbols) if manual.symbols else get_all_symbols()
        )
    else:
        # ---- 调度通道 ----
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

        symbol_pool = get_all_symbols()

    # ---- 3) 抽取幅度并生成事件 ----
    # 幅度优先级：手动指定 > 按概率分布随机（自动通道行为与改动前逐字一致）
    magnitude = (
        float(manual.magnitude)
        if manual is not None and manual.magnitude is not None
        else random_magnitude(winner)
    )
    generated = generate_event(winner, symbol_pool, magnitude=magnitude)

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
    # ⚠️ 必须把返回值（成功入队的连接数）收下来并放进 EventOutcome ——
    #    手动触发时要靠它回答“到底发给了几个连接”（见 EventOutcome 字段说明）。
    delivered_events = await broadcast.broadcast_event(
        event_type=winner,
        symbols=list(generated.symbols),
        magnitude=magnitude,
        description=(
            f"{EVENT_LABELS.get(winner, winner)}：影响 {len(generated.symbols)} 个品种"
        ),
        ts=now,
    )
    delivered_news = await broadcast.broadcast_news(news_items, ts=now)

    # ---- 9) 广播下一轮事件时刻（前端倒计时）----
    #   ★ 为何放在最后：它描述的是“事件已经发生之后的下一次”，
    #     与落库/新闻广播无先后依赖；放最后能让“先处理完事件本身，再告知节奏”。
    #   ⚠️ `_state.last_fire` 在**第 2 步**就已经更新成本轮时刻，
    #      所以这里取到的是**新一轮**的预计时刻（不是刚触发的那一次）。
    #      手动通道不改 `_state` → 推出去的是一组没变的值（幂等，无害）。
    await _broadcast_schedule(winner)

    return EventOutcome(
        event_type=winner,
        label=EVENT_LABELS.get(winner, winner),
        symbols=list(generated.symbols),
        magnitude=Decimal(str(magnitude)),
        directions=directions,
        news=news_items,
        superseded=list(superseded),
        ts=now,
        delivered_events=delivered_events,
        delivered_news=delivered_news,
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


async def verify_event_persisted(
    session: AsyncSession,
    outcome: EventOutcome,
) -> Dict[str, Any]:
    """**回读校验**：确认本次事件真的写进了库（而不是只“提交给了一个被跳过的任务”）。

    :param session: 只读查询用的会话（不写、不 commit）
    :param outcome: `trigger_event_now()` / `run_event_check()` 的结果
    :return: `{"channel_events", "news", "ok", "reason"}`

    ★★ 为什么不信任 `_persist_event` 的返回值：
       它经 `run_db_task` 保护，**DB 不可用或被熔断时静默返回 None** ——
       于是「写成功了」与「压根没执行」对调用方长得一模一样
       （docs/09 那类静默失效）。运维/拍摄需要一个能拿去向人交代的结论，
       所以这里用两个 COUNT 直查事实。

    ★ 匹配条件为什么是 (ts, event_type) 与 (ts, content 列表)：
       Mode A 的事件与新闻 `channel_id` 都是 NULL，而 ts 是本次触发的时间戳、
       content 是刚生成的那几条文案 —— 两者一起用足以定位本次写入，
       不依赖“刚插入的自增 ID”（它拿不到）也不依赖“表里最后一行”（并发会错）。
    """
    event_type = outcome.event_type
    expected_news = len(outcome.news)
    contents = [str(item.get("content", "")) for item in outcome.news]

    events_count = int(
        (
            await session.execute(
                select(func.count())
                .select_from(ChannelEvent)
                .where(
                    ChannelEvent.ts == int(outcome.ts),
                    ChannelEvent.event_type == EventType(event_type),
                )
            )
        ).scalar_one()
    )

    # 无新闻时不能拿 in_([]) 去查（会恒为 0，看起来像“少写了”）
    if contents:
        news_count = int(
            (
                await session.execute(
                    select(func.count())
                    .select_from(News)
                    .where(News.ts == int(outcome.ts), News.content.in_(contents))
                )
            ).scalar_one()
        )
    else:
        news_count = 0

    # ---- 判定与原因（失败必须给得出具体原因，不能只给一个 False）----
    reason: Optional[str] = None
    if events_count == 0 and news_count == 0 and expected_news > 0:
        reason = (
            "channel_events 与 news 都没有本次记录：落库很可能**被跳过了**"
            "（数据库不可用 / DB 任务处于熔断冷却中）—— 请查看后端日志里"
            " label='event.persist' 的条目"
        )
    elif events_count == 0:
        reason = "channel_events 未写入本次事件（news 写入了）"
    elif news_count != expected_news:
        reason = f"news 少写了 {expected_news - news_count} 行（期望 {expected_news}，实际 {news_count}）"

    ok = events_count >= 1 and news_count == expected_news
    return {
        "channel_events": events_count,
        "news": news_count,
        "ok": ok,
        "reason": reason,
    }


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

# 文件路径: backend/app/services/channel_engine.py
# 用途: **按频道的价格引擎注册表** —— Mode B / Mode C 频道的引擎生命周期与价格发布。
#
# 为什么需要这个文件（它是补齐设计文档里一直缺失的一环）
# ------------------------------------------------------------------
#   设计文档 13.1 的伪代码里有 `engine = get_channel_engine(channel_id)`，
#   但项目里**从来没有这个函数**：ModeBEngine / ModeCEngine 只被定义、没被实例化过。
#   而 Mode B/C 的核心玩法就是「每个频道一条独立行情，由该频道导演控制」，
#   所以必须有地方：
#     ① 按频道-mode 创建并持有引擎（Mode B → ModeBEngine，Mode C → ModeCEngine）
#     ② 把引擎产出的价格发布到「该频道口径」的行情里（market 的频道价格镜像）
#     ③ 记住频道的运行状态（running 才推进 tick）
#
# 【为什么状态缓存在内存而不是每次查库】
#   tick 是 500ms 级的热路径。若每帧都查一次 channels.status，
#   在无 PG 的本地环境会被熔断器挡住、在有 PG 的环境则是每秒 2 次无谓查询。
#   因此注册表里缓存 status，由「创建/开始/暂停/恢复/结束」这些写接口同步维护。
#   注册表是**进程内**的：多副本部署时每个副本各自维护（与 ws/manager 同样的取舍），
#   这是当前阶段的明确取舍，已在 docs/08 登记。
#
# 【事务边界】
#   本模块**不写数据库**（只读 channel.mode/director_id 用于建引擎）。
#   写操作（改价/事件/插针）由调用方（api/director.py）负责业务与日志落库。

from __future__ import annotations

import logging
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Dict, List, Mapping, Optional, Sequence

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.redis import RedisKeys, get_redis_client
from app.core.redis_guard import redis_available_now, run_redis_task
from app.models.base import ChannelMode, ChannelStatus
from app.models.channel import Channel
from app.services import market
from app.services import market_circuit
from app.services.broadcast import broadcast_market
from app.services.engine import (
    EVENT_TYPES,
    ModeBEngine,
    ModeCEngine,
    PriceEngine,
    PriceMap,
    get_all_symbols,
    now_ms,
)

logger = logging.getLogger(__name__)

__all__ = [
    "ChannelEngineEntry",
    "make_engine",
    "ensure_engine",
    "get_engine",
    "get_entry",
    "drop_engine",
    "reset_registry",
    "set_channel_status",
    "is_running",
    "active_channel_ids",
    "publish_prices",
    "set_price",
    "set_prices",
    "trigger_event",
    "manual_pin",
    "tick_channel",
    "tick_all_running",
    "sorted_row_prices",
]


# ===========================================================================
# 注册表条目
# ===========================================================================
@dataclass
class ChannelEngineEntry:
    """一个频道的运行时状态（引擎 + 状态缓存）。"""

    channel_id: int
    mode: str                       # "B" / "C"
    engine: PriceEngine
    status: str = ChannelStatus.WAITING.value
    director_id: Optional[int] = None
    tick_count: int = 0             # 该频道累计推进的 tick 数（用于 /health 与排查）
    broadcast_count: int = 0        # 累计广播次数

    @property
    def running(self) -> bool:
        """只有 running 状态才推进 tick（waiting/paused/ended 都不推进）。"""
        return self.status == ChannelStatus.RUNNING.value

    def as_dict(self) -> Dict[str, Any]:
        return {
            "channel_id": self.channel_id,
            "mode": self.mode,
            "status": self.status,
            "running": self.running,
            "tick_count": self.tick_count,
            "broadcast_count": self.broadcast_count,
        }


#: channel_id → 条目。进程级单例。
_REGISTRY: Dict[int, ChannelEngineEntry] = {}


def reset_registry() -> None:
    """清空注册表（测试隔离用）。

    ⚠️ 与 ws/manager.reset_manager 同样的注意点：**就地清空**而不是重建对象，
    否则已持有旧引用的模块会继续写旧字典，测试里断言永远为 0 却查不出原因。
    """
    _REGISTRY.clear()


# ===========================================================================
# 引擎创建
# ===========================================================================
def make_engine(mode: Any, channel_id: Optional[int] = None) -> PriceEngine:
    """按频道模式创建引擎。

    :param mode: "A" / "B" / "C"（字符串或 ChannelMode 枚举）
    :raises ValueError: Mode A 没有频道引擎（Mode A 是全局沙盒，走 tick_task）

    为什么 Mode A 要显式拒绝而不是「也建一个」：
      Mode A 的行情是**全局唯一**的（market 的全局镜像由 tick_task 推进）。
      若允许为某个频道建 Mode A 引擎，就会出现两条行情源互相覆盖。
    """
    value = mode.value if isinstance(mode, ChannelMode) else str(mode).upper()

    if value == ChannelMode.B.value:
        return ModeBEngine(channel_id=channel_id)
    if value == ChannelMode.C.value:
        return ModeCEngine(channel_id=channel_id)
    raise ValueError(
        f"Mode {value!r} 没有频道引擎：Mode A 是全局沙盒，其行情由 tick_task 推进"
    )


async def ensure_engine(session: AsyncSession, channel: Channel) -> ChannelEngineEntry:
    """确保该频道有引擎（没有则按 channel.mode 创建），并同步状态缓存。

    :return: 注册表条目

    幂等：已存在则只刷新 status / director_id，**不重建引擎** ——
    重建会把导演已经设好的价格路径全部丢掉（导演会以为「我刚插的针没了」）。
    """
    channel_id = int(channel.id)
    entry = _REGISTRY.get(channel_id)

    if entry is None:
        engine = make_engine(channel.mode, channel_id)
        entry = ChannelEngineEntry(
            channel_id=channel_id,
            mode=channel.mode.value if isinstance(channel.mode, ChannelMode) else str(channel.mode),
            engine=engine,
            status=_status_value(channel.status),
            director_id=channel.director_id,
        )
        _REGISTRY[channel_id] = entry
        logger.info(
            "已为频道 %s 创建 Mode %s 引擎（director=%s）",
            channel_id,
            entry.mode,
            channel.director_id,
        )
        return entry

    # 已存在：只同步可变的元信息
    entry.status = _status_value(channel.status)
    entry.director_id = channel.director_id
    return entry


def _status_value(status: Any) -> str:
    """把频道状态规范成字符串。"""
    if isinstance(status, ChannelStatus):
        return status.value
    return str(status)


def get_engine(channel_id: int) -> Optional[PriceEngine]:
    """取频道引擎；不存在返回 None（不创建）。"""
    entry = _REGISTRY.get(int(channel_id))
    return entry.engine if entry is not None else None


def get_entry(channel_id: int) -> Optional[ChannelEngineEntry]:
    """取注册表条目；不存在返回 None。"""
    return _REGISTRY.get(int(channel_id))


def drop_engine(channel_id: int) -> bool:
    """移除频道引擎并清掉它的频道价格（频道结束时调用）。

    :return: 是否确实移除了
    """
    channel_id = int(channel_id)
    removed = _REGISTRY.pop(channel_id, None) is not None
    market.clear_channel_prices(channel_id)
    if removed:
        logger.info("已移除频道 %s 的引擎与行情缓存", channel_id)
    return removed


def set_channel_status(channel_id: int, status: Any, *, drop_on_end: bool = True) -> Optional[ChannelEngineEntry]:
    """更新注册表里的频道状态（由 start/pause/resume/end 接口调用）。

    :param drop_on_end: 频道结束时是否顺便销毁引擎（默认 True，回收内存）
    """
    value = _status_value(status)
    entry = _REGISTRY.get(int(channel_id))

    if value == ChannelStatus.ENDED.value and drop_on_end:
        drop_engine(channel_id)
        return None

    if entry is not None:
        entry.status = value
    return entry


def is_running(channel_id: int) -> bool:
    """该频道当前是否处于 running（会推进 tick）。"""
    entry = _REGISTRY.get(int(channel_id))
    return bool(entry and entry.running)


def active_channel_ids() -> List[int]:
    """注册表里所有频道的 ID（排序）。"""
    return sorted(_REGISTRY)


def registry_snapshot() -> Dict[str, Any]:
    """注册表概览（供 /health 与调试）。"""
    entries = [entry.as_dict() for entry in _REGISTRY.values()]
    return {
        "channels": len(entries),
        "running": sum(1 for entry in entries if entry["running"]),
        "detail": entries,
    }


# ===========================================================================
# 价格发布
# ===========================================================================
def publish_prices(channel_id: int, prices: Optional[Mapping[str, Any]] = None) -> Dict[str, Decimal]:
    """把频道引擎的价格发布到「该频道口径」的行情镜像，并返回完整价格表。

    :param prices: 引擎产出的价格表；None 表示取引擎当前 snapshot
    :return: 该频道的完整价格表（频道价优先、其余用全局价补齐）

    ★ 为什么不能写进全局镜像：
      Mode A 与 Mode B/C 是**两套独立行情**。若把导演设的频道价写进全局镜像，
      同一个 MAT 会同时被「Mode A 的随机游走」与「导演的手动改价」写，
      两边互相覆盖 —— 导演改完 500ms 就被 tick 任务改回去。
    """
    engine = get_engine(channel_id)
    if engine is None:
        return market.get_all_prices(channel_id)

    table = dict(prices) if prices is not None else dict(engine.snapshot())
    market.set_channel_prices_local(channel_id, table)
    return market.get_all_prices(channel_id)


async def _persist_channel_prices(channel_id: int, prices: Mapping[str, Any]) -> None:
    """把频道价格写进 Redis（**尽力而为**，失败不影响游戏）。

    键用 RedisKeys.channel_price(channel_id, symbol)（设计文档既有的键规范）。
    Redis 不可用时静默跳过：价格的内存镜像才是权威，Redis 只是加速与跨进程共享。
    """
    if not redis_available_now():
        return

    def _make_coro():  # noqa: ANN202
        client = get_redis_client()
        pipe = client.pipeline()
        for symbol, price in prices.items():
            pipe.set(RedisKeys.channel_price(channel_id, symbol), str(price))
        return pipe.execute()

    try:
        await run_redis_task(_make_coro, label="channel.persist_prices", fallback=None)
    except Exception as exc:  # noqa: BLE001 - 持久化失败不影响游戏
        logger.debug("频道 %s 价格写 Redis 失败（忽略）：%s", channel_id, exc)


async def broadcast_prices(
    channel_id: int,
    prices: Mapping[str, Any],
    *,
    event_tag: Optional[str] = None,
) -> int:
    """把频道价格广播给该频道内的连接（type=tick）。

    :return: 入队成功的连接数

    ★★ 分数系统改造：同时广播**该频道引擎自己的**分数。
      为什么必须区分：Mode B/C 的引擎是**每个频道一份**（价格/分数都独立），
      若像以前那样不下发（或误读全局引擎），频道玩家看到的均分就是 Mode A 的。
      引擎不存在时（理论上走不到这里）退化为不下发，不抛异常。
    """
    entry = _REGISTRY.get(int(channel_id))
    engine = get_engine(channel_id)
    sent = await broadcast_market(
        prices,
        ts=now_ms(),
        event_tag=event_tag,
        channel_id=int(channel_id),
        averages=engine.snapshot_quantities_as_float() if engine is not None else None,
        # ★ 熔断状态（本频道自己那份）：前端据此显示倒计时与禁用开仓按钮。
        #   ⚠️ 必须用本频道的 scope —— 用全局的会让频道页显示错品种的锁。
        locked=market_circuit.locked_map(market_circuit.scope_of(channel_id)),
    )
    if entry is not None:
        entry.broadcast_count += 1
    return sent


# ===========================================================================
# 导演操作（改价 / 事件 / 插针）—— 引擎层封装
# ===========================================================================
def _require_engine(channel_id: int) -> PriceEngine:
    engine = get_engine(channel_id)
    if engine is None:
        raise RuntimeError(
            f"频道 {channel_id} 尚无价格引擎（请先 ensure_engine；"
            "通常意味着该频道不存在或不是 Mode B/C）"
        )
    return engine


async def set_price(channel_id: int, symbol: str, value: Any) -> PriceMap:
    """导演设置单个品种的价格（Mode C 主要用；Mode B 也可用于立即定点）。

    Mode B 的引擎没有 set_price，因此这里对 Mode B 走「插一个路径点」的实现，
    保证接口在两种模式下语义一致（导演不用记两套操作）。
    """
    engine = _require_engine(channel_id)
    if isinstance(engine, ModeBEngine):
        # Mode B：把当前价直接钉住，并把路径起点改为该价（否则会被回归拉走）
        engine.manual_pin(symbol, _pin_pct_from_target(engine, symbol, value))
    else:
        engine.set_price(symbol, value)  # type: ignore[attr-defined]

    prices = publish_prices(channel_id)
    await _persist_channel_prices(channel_id, prices)
    return dict(engine.snapshot())


def _pin_pct_from_target(engine: ModeBEngine, symbol: str, value: Any) -> Decimal:
    """算出「从现价到目标价」的百分比幅度（供 Mode B 用插针实现 set_price）。"""
    from app.services.engine.base import to_decimal

    current = engine.prices.get(symbol)
    if current is None or current <= 0:
        return Decimal("0")
    target = to_decimal(value)
    return (target / current) - Decimal("1")


async def set_prices(channel_id: int, prices_map: Mapping[str, Any]) -> PriceMap:
    """批量设置价格（导演一次改一整行）。"""
    engine = _require_engine(channel_id)
    for symbol, value in prices_map.items():
        if symbol not in engine.prices:
            continue  # 未知品种跳过（与 ModeC.set_prices 一致）
        await set_price(channel_id, symbol, value)
    result = publish_prices(channel_id)
    await _persist_channel_prices(channel_id, result)
    return dict(engine.snapshot())


async def trigger_event(
    channel_id: int,
    event_type: str,
    symbols: Optional[Sequence[str]] = None,
    magnitude: Optional[float] = None,
) -> PriceMap:
    """导演触发事件。

    :param event_type: quiz / monthly / final / adaptive / black_swan
    :param symbols:    受影响品种；None = 全部
    :param magnitude:  方向即正负（0.03 = 涨 3%）

    :raises ValueError: 未知事件类型
    """
    if event_type not in EVENT_TYPES:
        raise ValueError(f"未知事件类型 {event_type!r}（可选：{sorted(EVENT_TYPES)}）")

    engine = _require_engine(channel_id)
    engine.trigger_event(event_type, symbols, magnitude)

    prices = publish_prices(channel_id)
    await _persist_channel_prices(channel_id, prices)
    return dict(engine.snapshot())


async def manual_pin(
    channel_id: int,
    symbol: Optional[str],
    pct: Any,
    *,
    shift_path: bool = True,
) -> PriceMap:
    """导演插针（文字版 5.5）。

    :param symbol:    品种；None 表示对**全部品种**同时插针（大盘跳水效果）
    :param pct:       幅度，正负即方向（-0.08 = 瞬间砸低 8%）
    :param shift_path: 是否同步平移剩余路径（决策 #2：默认 True）

    Mode C 没有「路径」概念，插针等价于「乘上 (1+pct) 的改价」。
    """
    engine = _require_engine(channel_id)
    target_symbol = symbol or "*"

    if target_symbol == "*":
        if isinstance(engine, ModeBEngine):
            engine.manual_pin_all(pct, shift_path=shift_path)
        else:
            for code in get_all_symbols():
                engine.adjust_price(code, float(pct))  # type: ignore[attr-defined]
    else:
        if isinstance(engine, ModeBEngine):
            engine.manual_pin(target_symbol, pct, shift_path=shift_path)
        else:
            engine.adjust_price(target_symbol, float(pct))  # type: ignore[attr-defined]

    prices = publish_prices(channel_id)
    await _persist_channel_prices(channel_id, prices)
    return dict(engine.snapshot())


# ===========================================================================
# 推进 tick
# ===========================================================================
def tick_channel(channel_id: int) -> Optional[PriceMap]:
    """推进一个频道的 tick（同步，不广播）。

    :return: 新的价格表；该频道没有引擎 / 不在 running 时返回 None

    为什么同步：tick 任务每 500ms 跑一次，其中「算价」是纯计算（无 I/O），
    广播与持久化才是异步的。分开之后 tick 任务可以一次性收集所有频道的新价，
    再批量 await 广播，减少事件循环的调度次数。
    """
    entry = _REGISTRY.get(int(channel_id))
    if entry is None or not entry.running:
        return None

    prices = entry.engine.tick()
    entry.tick_count += 1
    market.set_channel_prices_local(channel_id, prices)
    return prices


def tick_all_running() -> Dict[int, PriceMap]:
    """推进所有 running 频道的 tick。

    :return: {channel_id: 新价格表}（只含真正推进了的频道）
    """
    produced: Dict[int, PriceMap] = {}
    for channel_id, entry in list(_REGISTRY.items()):
        if not entry.running:
            continue
        prices = tick_channel(channel_id)
        if prices is not None:
            produced[channel_id] = dict(prices)
    return produced


def sorted_row_prices(channel_id: int) -> Dict[str, Decimal]:
    """该频道的完整价格表（字段顺序固定，便于前端渲染与 K 线写入）。"""
    all_prices = market.get_all_prices(channel_id)
    return {symbol: all_prices[symbol] for symbol in get_all_symbols() if symbol in all_prices}

# 文件路径: backend/app/services/market.py
# 用途: 行情服务 —— 最新价读写（Redis）、内存镜像、K 线追加与读取。
#
# 设计说明
# ------------------------------------------------------------------
# 【为什么需要「内存镜像」】
#   价格读取是**同步**调用（position.unrealized_pnl / margin_ratio 等在纯计算里用），
#   而 Redis 读写是异步的。若把 get_current_price 改成 async，会波及
#   trade / position / liquidation 三件套的全部函数签名（以及已有测试）。
#   因此这里采用「写异步、读同步」的结构：
#
#       写：update_price() / update_prices() → 写 Redis + 立即更新内存镜像
#       读：get_current_price() → 直接读内存镜像（无 await，极快）
#       同步：refresh_from_redis() → 从 Redis 拉回镜像（启动时与定时补偿）
#
#   这样调用方（含同步的盈亏计算）完全不用改，且读路径零 IO。
#
# 【数据落点】（键名全部取自 core/redis.RedisKeys，不手写字符串）
#   jf:market:prices             Hash  symbol -> price   全品种最新价（首屏一次性拉取）
#   jf:tick:{symbol}             Hash  price/ts/change_pct  单品种最新快照
#   jf:kline:{symbol}:{period}   List  JSON 数组             K 线（只写基础周期，见下）
#
# 【K 线：只写基础周期，其余周期读取时聚合】
#   500ms 一个 tick、11 个品种，若同时写 1m/5m/15m/1h/1d 五个周期，
#   就是 110 次 Redis 写/秒。因此**写入只落基础周期 1m**，
#   get_kline() 需要更长周期时现场把 1m 聚合上去（读取频率远低于写入）。
#
# 【前提：tick 按时间单调到达】
#   append_tick_to_kline() 只与 List 的**最后一个**元素比较时间桶，
#   因此依赖 tick 单调递增。生产环境中 tick 由调度器每 500ms 顺序产生，天然满足。
#   若传入乱序（早于当前最后一根）的 tick，会**新建**一根 K 线而不是回填历史，
#   这里故意不做回填：回填需要扫描全 List、代价高，而反序输入意味着调用方有 bug，
#   应当尽早暴露（tests/test_market.py 里钉住了这一行为）。
#
# 【未完成 K 线的表示】
#   K 线 List 的**最后一个元素**是当前正在走的、尚未收线的 K 线。
#   收线无需额外操作：当新 tick 落入下一个时间桶时，直接 RPUSH 新元素，
#   上一个元素自然成为已收线的完整 K 线（不再被修改）。
#   这样无需额外键（RedisKeys 里也没有"当前K线"键），语义简单一致。
#
# 【是否记成交量】
#   设计文档未定义成交量概念（只有价），故 K 线只存 o/h/l/c，
#   不臆造 volume 字段。前端 Lightweight Charts 需要 {time,open,high,low,close}，
#   由 to_lightweight_bars() 负责转换。

from __future__ import annotations

import asyncio
import json
import logging
import weakref
from decimal import Decimal
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence

from app.core.exceptions import SymbolNotFoundError
from app.core.redis import RedisKeys, get_redis_client
from app.core.redis_guard import redis_available_now, run_redis_task
from app.services.engine.base import clamp_price, now_ms, quantize_price, to_decimal
from app.services.engine.symbols import (
    CLASS_CODES,
    CLASS_TOTALS,
    SUBJECT_AVERAGES,
    SYMBOLS,
    get_all_symbols,
    get_initial,
)

logger = logging.getLogger(__name__)

__all__ = [
    # 常量
    "KLINE_PERIODS",
    "KLINE_BASE_PERIOD",
    "KLINE_MAX_BARS",
    "DEFAULT_KLINE_LIMIT",
    "MAX_KLINE_LIMIT",
    # 同步读（内存镜像）
    "get_current_price",
    "get_all_prices",
    "set_price_local",
    "set_prices_local",
    "clear_price_cache",
    "mirror_snapshot",
    "is_price_known",
    # ★ 分数（均分 / 总分）镜像 —— 分数系统改造新增
    "get_average",
    "get_class_total",
    "get_quantity",
    "get_all_averages",
    "get_all_class_totals",
    "get_all_quantities",
    "set_quantities_local",
    "quantities_mirror_snapshot",
    "clear_quantities_mirror",
    # 频道价格（Mode B / C）
    "get_channel_price",
    "set_channel_prices_local",
    "clear_channel_prices",
    "known_channel_ids",
    # 异步写
    "update_price",
    "update_prices",
    "refresh_from_redis",
    "refresh_quantities_from_redis",
    "sync_quantities",
    "publish_tick",
    # K 线
    "append_tick_to_kline",
    "get_kline",
    "to_lightweight_bars",
    "normalize_period",
    "period_seconds",
    "bucket_start",
    "aggregate_bars",
]

# ===========================================================================
# 常量
# ===========================================================================
# 支持的 K 线周期 → 秒数。前端 K 线图的下拉列表直接取这里的键。
KLINE_PERIODS: Dict[str, int] = {
    "1m": 60,
    "5m": 300,
    "15m": 900,
    "30m": 1800,
    "1h": 3600,
    "4h": 14400,
    "1d": 86400,
}

# 基础周期：**唯一**被写入 Redis 的周期（见文件头说明）
KLINE_BASE_PERIOD: str = "1m"

# 每个品种每个周期最多保留的 K 线根数（LTRIM 用），防止 Redis 无限增长。
# 1500 根 1m ≈ 25 小时，已足够前端展示与回放。
KLINE_MAX_BARS: int = 1500

# 默认 / 最大查询根数
DEFAULT_KLINE_LIMIT: int = 200
MAX_KLINE_LIMIT: int = KLINE_MAX_BARS

# ===========================================================================
# 内存镜像（同步读的唯一数据源）
# ===========================================================================
# 结构：symbol -> Decimal 最新价。进程级字典，写入方为 update_price(s) 与 refresh_from_redis。
#
# 这是 **Mode A（全局沙盒）** 的价格空间。
_PRICE_MIRROR: Dict[str, Decimal] = {}

# ---------------------------------------------------------------------------
# 按频道的价格镜像（Mode B / Mode C）
# ---------------------------------------------------------------------------
# 为什么需要它：
#   Mode B/C 的行情是**每个频道独立**的（文字版 4.4：频道内账户独立；
#   设计文档 7.4/7.5：导演控制自己频道的价格）。
#   若频道价格直接写进全局 _PRICE_MIRROR，就会与 Mode A 互相污染：
#   某个导演把 MAT 改成 3.00，所有在 Mode A 玩的玩家行情也跟着变。
#   因此频道价格单独一张表：channel_id -> {symbol: Decimal}。
#
# 解析规则（见 get_current_price）：
#   传了 channel_id 且该频道有该品种的价格 → 用频道价
#   否则（没传 / 频道没有该价） → 回退全局价
#   这样 Mode A 的调用方（不传 channel_id）行为完全不变（向后兼容）。
_CHANNEL_PRICE_MIRROR: Dict[int, Dict[str, Decimal]] = {}

# ---------------------------------------------------------------------------
# ★★ 分数（均分 / 总分）镜像 —— 分数系统改造（2026-10-12）
# ---------------------------------------------------------------------------
# 为什么分数需要镜像（而不只是活在引擎实例里）：
#   1) `/api/symbols` 是**公开且无状态**接口（不持有引擎引用），
#      它要把「当前均分」下发出去，只能读一个进程级快照；
#   2) 进程重启后引擎要能恢复上次的分数（与价格用同一条路：Redis）。
#
# 与价格镜像的关键差异：
#   · 价格镜像由 tick 每 500ms 覆一遍；分数**只在考试时变**，
#     因此写 Redis 前会先比一下镜像与当前值，**没变就不写**（见 sync_quantities）。
#   · 分数的主人是**引擎实例**（PriceEngine.averages / .class_totals）；
#     镜像只是“引擎状态的对外投影”，引擎才是真源。
#     ⚠️ 因此**不**提供 set_quantity_local 之类的单点写入接口 ——
#        能从两个地方改分数，就必然出现两套口径（docs/09 S8）。
#
# 只存“已变化”的那些键：镜像里没有的键 → 回退到 symbols.py 的初始值。
_AVERAGE_MIRROR: Dict[str, Decimal] = {}
_CLASS_TOTAL_MIRROR: Dict[str, Decimal] = {}

# “已经写进 Redis 的那一份”分数快照（进程级）。
# ★ 为什么不能拿镜像当“已持久化”的依据：镜像在 sync_quantities 里**先于** Redis
#   写入被更新，拿它比较永远相等（每次都少写一遍，于是重启后丢分）。
#   因此用一个独立的快照记录“Redis 里那一份是多少”（见 sync_quantities）。
_QUANTITY_PERSISTED: Dict[str, Decimal] = {}

# K 线「读-改-写」的串行锁。
# tick 任务虽是单写入者，但 API/事件任务也可能追加，读改写（LINDEX → LSET/RPUSH）
# 之间存在竞争窗口，故用锁串行化。K 线写入仅约 22 次/秒，锁开销可忽略。
#
# ⚠️ 为什么是「每个事件循环一把锁」而不是模块级单把 Lock：
#   asyncio.Lock 会在首次使用时绑定到当前事件循环，之后在**另一个**循环里使用会抛
#   RuntimeError（got Future attached to a different loop）。
#   pytest-asyncio 每个用例新建一个 loop，若用模块级单锁，第二个用例就会挂。
#   因此按事件循环维度存放（WeakKeyDictionary 会在 loop 回收后自动清理）。
_kline_locks: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock]" = (
    weakref.WeakKeyDictionary()
)


def _get_kline_lock() -> asyncio.Lock:
    """取得（惰性创建）当前事件循环对应的 K 线写入锁。"""
    loop = asyncio.get_running_loop()
    lock = _kline_locks.get(loop)
    if lock is None:
        lock = asyncio.Lock()
        _kline_locks[loop] = lock
    return lock


# ===========================================================================
# 符号与价格校验
# ===========================================================================
def _require_symbol(symbol: str) -> str:
    """校验品种代码，非法则抛 SymbolNotFoundError。"""
    if symbol not in SYMBOLS:
        raise SymbolNotFoundError(f"未知品种 {symbol!r}")
    return symbol


def _normalize_price(price: Any) -> Decimal:
    """把任意数值规范为合法价格：非正拒绝、超界夹取、量化到 4 位小数。

    ⚠️ 校验顺序很重要：**必须先判正负，再夹取**。
       反过来写的话，clamp_price(0) 会先把 0 夹成 MIN_PRICE(0.0001)，
       此后的 "value <= 0" 永远不成立，非法价格就被静默接受了
       （这个 bug 就是被 tests/test_market.py 里的非正价格用例抓到的）。

    :raises ValueError: 价格非正（0 或负数），这类输入一定是 bug，不能静默夹取
    """
    raw = to_decimal(price)
    if raw <= 0:
        raise ValueError(f"价格必须为正，收到 {price!r}")
    return quantize_price(clamp_price(raw))


# ===========================================================================
# 同步读（内存镜像）
# ===========================================================================
def get_current_price(symbol: str, channel_id: Optional[int] = None) -> Decimal:
    """取某品种当前价格（**同步**，读内存镜像）。

    优先级（用于支持 Mode B/C 的独立行情）：
      1) 传了 channel_id 且该频道有该品种价格 → **频道价**
      2) 全局镜像（Mode A 的行情）
      3) 引擎初始价（兜底，保证任何时刻都不抛异常、不返回 None）

    :param channel_id: 频道 ID；None（默认）表示 Mode A 全局行情。
        注意 Mode A 的频道哨兵值 0 与 None 都表示「全局」，两者等价。
    :raises SymbolNotFoundError: 品种代码不存在
    """
    _require_symbol(symbol)

    if channel_id is not None:
        channel_prices = _CHANNEL_PRICE_MIRROR.get(int(channel_id))
        if channel_prices:
            price = channel_prices.get(symbol)
            if price is not None:
                return price

    price = _PRICE_MIRROR.get(symbol)
    if price is None:
        return get_initial(symbol)
    return price


def get_all_prices(channel_id: Optional[int] = None) -> Dict[str, Decimal]:
    """取全部品种的当前价（同步）。缺失的品种用初始价补齐，返回的字典总是完整的。

    :param channel_id: 频道 ID；None 表示 Mode A 全局行情。
        频道已有价格的品种用频道价，其余用全局价补齐 ——
        这样频道刚建立、导演还没改过价时，玩家看到的是与全局一致的行情，
        而不是一堆初始价。
    """
    base = {symbol: _PRICE_MIRROR.get(symbol, get_initial(symbol)) for symbol in get_all_symbols()}
    if channel_id is not None:
        channel_prices = _CHANNEL_PRICE_MIRROR.get(int(channel_id))
        if channel_prices:
            base.update(channel_prices)
    return base


# ===========================================================================
# 频道价格（Mode B / Mode C）
# ===========================================================================
def get_channel_price(channel_id: int, symbol: str) -> Optional[Decimal]:
    """取某频道里某品种的价格；该频道没有该品种时返回 None。

    与 get_current_price 的区别：本函数**不**回退到全局价，
    让调用方（如频道引擎的 tick）能分辨「频道已设定」与「尚未设定」。
    """
    _require_symbol(symbol)
    return _CHANNEL_PRICE_MIRROR.get(int(channel_id), {}).get(symbol)


def set_channel_prices_local(channel_id: int, prices: Mapping[str, Any]) -> Dict[str, Decimal]:
    """批量写入某频道的内存价格镜像（同步，不碰 Redis）。

    未知品种与非法价格会被跳过（与 set_prices_local 一致）：
    批量注入里混入一个坏值不应导致整批失败。

    :return: 实际写入的 {symbol: price}
    """
    bucket = _CHANNEL_PRICE_MIRROR.setdefault(int(channel_id), {})
    applied: Dict[str, Decimal] = {}
    for symbol, price in prices.items():
        if symbol not in SYMBOLS:
            continue
        try:
            value = _normalize_price(price)
        except ValueError:
            continue
        bucket[symbol] = value
        applied[symbol] = value
    return applied


def clear_channel_prices(channel_id: Optional[int] = None) -> None:
    """清空频道价格镜像（channel_id 为 None 时清空全部）。

    频道结束时调用，避免内存里留下已结束频道的行情。
    """
    if channel_id is None:
        _CHANNEL_PRICE_MIRROR.clear()
        return
    _CHANNEL_PRICE_MIRROR.pop(int(channel_id), None)


def known_channel_ids() -> List[int]:
    """当前内存里持有价格的频道 ID 列表（排序，便于测试与调试）。"""
    return sorted(_CHANNEL_PRICE_MIRROR)


def is_price_known(symbol: str, channel_id: Optional[int] = None) -> bool:
    """该品种是否已有真实行情（镜像里存在）。用于判断是否仍在用兜底初始价。"""
    if channel_id is not None:
        channel_prices = _CHANNEL_PRICE_MIRROR.get(int(channel_id))
        if channel_prices and symbol in channel_prices:
            return True
    return symbol in _PRICE_MIRROR


def set_price_local(symbol: str, price: Any) -> Decimal:
    """**只写内存镜像**，不碰 Redis（同步）。

    用途：
      1) 单元测试注入价格（无需 Redis）
      2) Redis 不可用时的降级写（保证引擎仍能推进）

    正式写路径请用 update_price()（会同步写 Redis）。
    """
    _require_symbol(symbol)
    value = _normalize_price(price)
    _PRICE_MIRROR[symbol] = value
    return value


def set_prices_local(prices: Mapping[str, Any]) -> Dict[str, Decimal]:
    """批量只写内存镜像（同步）。未知品种与非法价格会被跳过，不抛异常。

    跳过而非抛错：批量注入里混入一个坏值不应导致整批失败。
    """
    applied: Dict[str, Decimal] = {}
    for symbol, price in prices.items():
        if symbol not in SYMBOLS:
            continue
        try:
            applied[symbol] = set_price_local(symbol, price)
        except ValueError:
            continue
    return applied


def clear_price_cache() -> None:
    """清空内存镜像（测试隔离、频道重置用）。

    ⚠️ 同时清空**频道价格镜像**与**分数镜像**：只清一部分，
    会导致测试之间互相污染（上一个用例设的频道价/考过的分数继续生效）。
    """
    _PRICE_MIRROR.clear()
    _CHANNEL_PRICE_MIRROR.clear()
    _AVERAGE_MIRROR.clear()
    _CLASS_TOTAL_MIRROR.clear()
    _QUANTITY_PERSISTED.clear()


def mirror_snapshot(channel_id: Optional[int] = None) -> Dict[str, Decimal]:
    """返回内存镜像的**浅拷贝**，供调试与断言，外部修改不影响内部状态。

    :param channel_id: 传了则返回「该频道口径」的完整价格表（频道价优先、
        其余用全局价补齐）；不传则是纯全局镜像（Mode A，保持原行为）。
    """
    if channel_id is None:
        return dict(_PRICE_MIRROR)
    return get_all_prices(channel_id)


# ===========================================================================
# ★ 分数（均分 / 总分）镜像 —— 分数系统改造（2026-10-12）
# ===========================================================================
def set_quantities_local(
    averages: Optional[Mapping[str, Any]] = None,
    class_totals: Optional[Mapping[str, Any]] = None,
) -> None:
    """把引擎当前的分数同步到内存镜像（同步、无 IO）。

    调用时机：引擎初始化完成后、以及每次 tick 后（见 tasks/tick_task）。
    ⚠️ 本函数**不写 Redis**（写 Redis 是 async 的 sync_quantities 的事）：
      拆开的理由是“热路径不该因 Redis 卡住”—— 镜像先更新，
      即使 Redis 挂了，接口/广播照样能拿到正确分数。
    """
    if averages:
        for symbol, value in averages.items():
            try:
                _AVERAGE_MIRROR[symbol] = quantize_price(to_decimal(value))
            except (ValueError, TypeError):
                continue
    if class_totals:
        for symbol, value in class_totals.items():
            try:
                _CLASS_TOTAL_MIRROR[symbol] = quantize_price(to_decimal(value))
            except (ValueError, TypeError):
                continue


def get_average(symbol: str) -> Decimal:
    """**科目**当前均分（镜像优先；镜像没有则回退初始均分）。

    ★ 为什么可以回退：镜像只在“引擎跑过至少一轮”后才会被填充。
      未启动调度器（测试、或 ENABLE_SCHEDULER=false）时镜像为空，
      此时回退到初始值 → 行为与改造前**逐字一致**。
    """
    if symbol in _AVERAGE_MIRROR:
        return _AVERAGE_MIRROR[symbol]
    return SUBJECT_AVERAGES.get(symbol, get_initial(symbol))


def get_class_total(symbol: str) -> Decimal:
    """**班级**当前平均总分（镜像优先；否则回退初始总分）。"""
    if symbol in _CLASS_TOTAL_MIRROR:
        return _CLASS_TOTAL_MIRROR[symbol]
    return CLASS_TOTALS.get(symbol, get_initial(symbol))


def get_quantity(symbol: str) -> Decimal:
    """取该品种的当前分数：科目→均分，班级→平均总分。"""
    if symbol in SUBJECT_AVERAGES:
        return get_average(symbol)
    if symbol in CLASS_TOTALS:
        return get_class_total(symbol)
    raise SymbolNotFoundError(symbol)


def get_all_averages() -> Dict[str, Decimal]:
    """全部 8 科的当前均分（未变化的用初始值补齐）。"""
    return {code: get_average(code) for code in SUBJECT_AVERAGES}


def get_all_class_totals() -> Dict[str, Decimal]:
    """全部 3 班的当前平均总分。"""
    return {code: get_class_total(code) for code in CLASS_TOTALS}


def get_all_quantities() -> Dict[str, Decimal]:
    """全部 11 个品种的当前分数（键集与 get_all_prices() 对齐）。

    ★ 前端就拿它更新「均分」那一列（WS 的 tick 载荷 averages 用的就是这个映射）。
    """
    merged: Dict[str, Decimal] = {}
    merged.update(get_all_averages())
    merged.update(get_all_class_totals())
    # 按 SYMBOLS 声明顺序重排：保证与 prices / 前端列表顺序一致
    return {symbol: merged[symbol] for symbol in get_all_symbols() if symbol in merged}


def quantities_mirror_snapshot() -> Dict[str, Decimal]:
    """分数镜像的浅拷贝（供调试与断言）。只含“已变化”的键。"""
    merged: Dict[str, Decimal] = dict(_AVERAGE_MIRROR)
    merged.update(_CLASS_TOTAL_MIRROR)
    return merged


def clear_quantities_mirror() -> None:
    """清空分数镜像（测试隔离用）。"""
    _AVERAGE_MIRROR.clear()
    _CLASS_TOTAL_MIRROR.clear()
    _QUANTITY_PERSISTED.clear()


async def sync_quantities(
    averages: Optional[Mapping[str, Any]] = None,
    class_totals: Optional[Mapping[str, Any]] = None,
) -> bool:
    """把分数同步到内存镜像 + Redis（仅在**发生变化**时才写）。

    :return: 是否真的发出了 Redis 写（False = 没必要写 / Redis 不可用）

    ★ 为什么要“没变就不写”：
      本函数在 500ms 热路径上被调用（tick 后），而分数**只在考试时才变**。
      不加判断的话，每秒会往 Redis 写两遍平均分与总分 ——
      而它们几十秒都不动一下，纯属浪费带宽与连接。
    """
    set_quantities_local(averages, class_totals)

    # 只有“本轮传入的值与镜像里的不一致”的那些键才需要落 Redis。
    # 注意：镜像刚被 set_quantities_local 覆盖，所以这里要拿**传入值**重算 diff。
    changed: Dict[str, str] = {}
    # ★ “已落库快照”必须存 **Decimal**（与比较对象同类型）：
    #   第一版把它和 Redis 载荷（str）混用一个字典 →
    #   `Decimal("81.0000") != "81.0000"` 永远成立 → **每帧都重写**，
    #   “没变就不写”静默失效（D2 当场变红，被脚本抓到）。
    persisted: Dict[str, Decimal] = {}
    if averages:
        for symbol, value in averages.items():
            normalized = quantize_price(to_decimal(value))
            persisted[symbol] = normalized
            if _QUANTITY_PERSISTED.get(symbol) != normalized:
                changed[symbol] = str(normalized)
    if class_totals:
        for symbol, value in class_totals.items():
            normalized = quantize_price(to_decimal(value))
            persisted[symbol] = normalized
            if _QUANTITY_PERSISTED.get(symbol) != normalized:
                changed[symbol] = str(normalized)

    if not changed:
        return False

    # ★ 分开写两类键（而不是混一个 Hash）：科目均分与班级总分量纲不同，
    #   混在一起后“键集”就无法自证是 8 科还是 3 班（将来新增品种也没法校验）。
    avg_items = {
        symbol: payload
        for symbol, payload in changed.items()
        if symbol in SUBJECT_AVERAGES
    }
    total_items = {
        symbol: payload
        for symbol, payload in changed.items()
        if symbol in CLASS_TOTALS
    }

    async def _job() -> None:
        redis = get_redis_client()
        pipe = redis.pipeline()
        if avg_items:
            pipe.hset(RedisKeys.market_latest_averages(), mapping=avg_items)
        if total_items:
            pipe.hset(RedisKeys.market_latest_class_totals(), mapping=total_items)
        await pipe.execute()

    # 与价格同源：Redis 挂掉时 2s 内返回并熔断，镜像保持已更新（不影响行情与接口）
    await run_redis_task(_job, label="market.sync_quantities", fallback=None, allow_probe=False)
    # 只有真的写成功（没过熔断）才推进“已落库”快照；
    # 否则 Redis 恢复后这批变化就永远不会被重写 —— 重启后会丢分。
    if redis_available_now():
        _QUANTITY_PERSISTED.update(persisted)
        return True
    return False


async def refresh_quantities_from_redis() -> int:
    """从 Redis 把分数拉回内存镜像（应用启动时调用）。

    :return: 成功刷新的分数个数（两类键合计）

    ★ 不做这一步的后果：进程重启后镜像为空 → 接口与广播都回退到**初始值**，
      而价格却从 Redis 恢复了 → 出现「价格 7.86、均分 81」这种自相矛盾，
      而且它不报任何错（属于 docs/09 S2：数据丢了但没人吵）。
    """

    async def _job() -> Dict[str, Dict[str, str]]:
        redis = get_redis_client()
        pipe = redis.pipeline()
        pipe.hgetall(RedisKeys.market_latest_averages())
        pipe.hgetall(RedisKeys.market_latest_class_totals())
        rows = await pipe.execute()
        return {"averages": rows[0] or {}, "class_totals": rows[1] or {}}

    raw = await run_redis_task(_job, label="market.refresh_quantities", fallback=None)
    if raw is None:
        return 0

    refreshed = 0
    for key, mirror in (("averages", _AVERAGE_MIRROR), ("class_totals", _CLASS_TOTAL_MIRROR)):
        for symbol, value in (raw.get(key) or {}).items():
            if symbol not in SYMBOLS:
                continue
            try:
                parsed = _normalize_price(value)
            except (ValueError, ArithmeticError):
                continue
            if parsed <= 0:
                continue
            mirror[symbol] = parsed
            _QUANTITY_PERSISTED[symbol] = parsed
            refreshed += 1
    return refreshed


# ===========================================================================
# 异步写（Redis + 镜像）
# ===========================================================================
async def update_price(
    symbol: str,
    price: Any,
    ts: Optional[int] = None,
    write_tick_snapshot: bool = True,
) -> Decimal:
    """写入单品种最新价：写 Redis（最新价 Hash + tick 快照）并更新内存镜像。

    :param symbol: 品种代码
    :param price:  价格
    :param ts:     epoch 毫秒；None 表示取当前时间
    :param write_tick_snapshot: 是否写 jf:tick:{symbol} 快照（含涨跌幅）
    :return: 规范化后的价格

    Redis 写失败**不抛出**：行情推进不应因缓存层故障而中断，
    此时镜像仍会更新（引擎与撮合继续工作），只记 warning。
    """
    _require_symbol(symbol)
    value = _normalize_price(price)

    if write_tick_snapshot:
        # 带快照的路径复用批量实现，避免两处各写一份 Redis 写入代码
        applied = await update_prices({symbol: value}, ts=ts)
        return applied.get(symbol, value)

    # 不带快照：只更新镜像与全品种最新价 Hash
    _PRICE_MIRROR[symbol] = value

    async def _job() -> None:
        redis = get_redis_client()
        await redis.hset(RedisKeys.market_latest_prices(), symbol, str(value))

    # 经 run_redis_task：Redis 不可用时 2s 内返回并熔断，
    # 后续 tick 零开销跳过（内存镜像已更新，行情不受影响）。
    # 经 run_redis_task：Redis 不可用时 2s 内返回并熔断，
    # 后续 tick 零开销跳过（内存镜像已更新，行情不受影响）。
    # allow_probe=False —— 这是 500ms 热路径，不允许充当恢复探针（见 core/circuit.py）。
    await run_redis_task(_job, label="market.update_price", fallback=None, allow_probe=False)
    return value


async def update_prices(prices: Mapping[str, Any], ts: Optional[int] = None) -> Dict[str, Decimal]:
    """批量写入多个品种的最新价（tick 任务每 500ms 调用一次）。

    一次 pipeline 写两类键：
      · jf:market:prices   全品种最新价 Hash（前端首屏一次性拉取）
      · jf:tick:{symbol}   单品种 tick 快照（price / ts / change_pct）

    ⚠️ 为什么快照必须在这里写：tick 主循环走的是**批量**路径，
       若快照只在 update_price（单品种）里写，生产环境根本没人调它，
       jf:tick:{symbol} 将永远是空的，前端切到单品种页面就拿不到涨跌幅。

    :return: 成功写入的 {symbol: price}
    """
    stamp = int(ts) if ts is not None else now_ms()
    applied: Dict[str, Decimal] = {}
    changes: Dict[str, Decimal] = {}

    # 先批量更新镜像（同步、无 IO），并记录涨跌幅（必须在覆盖之前取前值）
    for symbol, price in prices.items():
        if symbol not in SYMBOLS:
            continue
        previous = _PRICE_MIRROR.get(symbol)
        try:
            value = set_price_local(symbol, price)
        except ValueError:
            continue
        applied[symbol] = value
        if previous is not None and previous > 0:
            changes[symbol] = (value - previous) / previous

    if not applied:
        return applied

    async def _job() -> None:
        redis = get_redis_client()
        pipe = redis.pipeline()
        latest_key = RedisKeys.market_latest_prices()
        for symbol, value in applied.items():
            pipe.hset(latest_key, symbol, str(value))
            snapshot: Dict[str, str] = {"price": str(value), "ts": str(stamp)}
            if symbol in changes:
                snapshot["change_pct"] = f"{changes[symbol]:.8f}"
            pipe.hset(RedisKeys.market_tick(symbol), mapping=snapshot)
        await pipe.execute()

    # 经 run_redis_task 保护：Redis 挂掉时本次最多花 2s，之后 30s 内全部零开销跳过。
    # 注意：内存镜像在上面已经更新完毕，因此行情、撮合、盈亏、爆仓判断全部照常。
    # allow_probe=False —— 热路径不当探针。
    await run_redis_task(_job, label="market.update_prices", fallback=None, allow_probe=False)

    return applied


async def publish_tick(
    prices: Mapping[str, Any],
    ts: Optional[int] = None,
    event_tag: Optional[str] = None,
    write_kline: bool = True,
) -> Dict[str, Decimal]:
    """一次 tick 的完整发布：写最新价 → 追加 K 线。

    这是 tick 任务唯一需要调用的入口，把「写行情 + 更新 K 线」打包，
    避免调用方漏掉其中一步导致 K 线与最新价不一致。

    :param write_kline: 是否同时追加基础周期 K 线
    :return: 实际写入的 {symbol: price}
    """
    stamp = int(ts) if ts is not None else now_ms()
    applied = await update_prices(prices, ts=stamp)

    if write_kline and applied:
        await asyncio.gather(
            *(append_tick_to_kline(symbol, value, stamp) for symbol, value in applied.items()),
            return_exceptions=True,  # 单个品种 K 线写失败不影响其它品种
        )

    return applied


async def refresh_from_redis(symbols: Optional[Iterable[str]] = None) -> int:
    """从 Redis 把最新价拉回内存镜像（应用启动、以及定时补偿用）。

    :param symbols: 只刷新指定品种；None 表示全部
    :return: 成功刷新的品种数

    典型使用：进程启动时调用一次 → 镜像被真实行情填满，
    此后 get_current_price() 不再走初始价兜底。

    Redis 不可用时返回 0（不抛异常），镜像保持原样。
    """
    targets = list(symbols) if symbols is not None else get_all_symbols()

    async def _job() -> Dict[str, str]:
        redis = get_redis_client()
        return await redis.hgetall(RedisKeys.market_latest_prices())

    raw = await run_redis_task(_job, label="market.refresh_from_redis", fallback=None)
    if raw is None:
        # Redis 不可用（或被熔断跳过）→ 镜像保持原样，不报错
        return 0

    refreshed = 0
    for symbol in targets:
        if symbol not in SYMBOLS:
            continue
        value = raw.get(symbol)
        if value is None:
            continue
        try:
            _PRICE_MIRROR[symbol] = _normalize_price(value)
            refreshed += 1
        except (ValueError, ArithmeticError):
            continue
    return refreshed


# ===========================================================================
# K 线：周期与时间桶
# ===========================================================================
def normalize_period(period: Optional[str]) -> str:
    """把周期字符串规范化为 KLINE_PERIODS 中的键。

    :raises ValueError: 周期不受支持
    """
    key = (period or KLINE_BASE_PERIOD).strip().lower()
    if key not in KLINE_PERIODS:
        raise ValueError(f"不支持的 K 线周期 {period!r}，可选：{', '.join(KLINE_PERIODS)}")
    return key


def period_seconds(period: Optional[str] = None) -> int:
    """周期对应的秒数。"""
    return KLINE_PERIODS[normalize_period(period)]


def bucket_start(ts: int, period: Optional[str] = None) -> int:
    """求 ts 所属 K 线时间桶的起始毫秒（左闭右开，对齐到周期整数倍）。

    例：1m 周期下 ts=12:34:56 → 12:34:00。
    用整数除法而非取模运算，保证对 epoch 毫秒正确且不受时区影响（UTC 对齐）。
    """
    size_ms = period_seconds(period) * 1000
    return (int(ts) // size_ms) * size_ms


# ===========================================================================
# K 线：追加
# ===========================================================================
async def append_tick_to_kline(
    symbol: str,
    price: Any,
    ts: int,
    period: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """把一个 tick 追加进 K 线（默认写基础周期 1m）。

    行为：
      · 若最后一个元素属于同一时间桶 → LSET 原地更新它（更新 h/l/c，o 不变）
      · 否则 → RPUSH 一个新元素，并 LTRIM 保留最近 KLINE_MAX_BARS 根

    :return: 更新后的 K 线字典 {"t","o","h","l","c"}；Redis 失败返回 None
    """
    _require_symbol(symbol)
    key = RedisKeys.market_kline(symbol, normalize_period(period))
    stamp = int(ts)
    bucket = bucket_start(stamp, period)
    value = _normalize_price(price)

    # 快路径：Redis 已被熔断时直接返回，连锁都不抢（
    # 否则 11 个品种的并发追加会排队等锁，白白拉长首个 tick）。
    if not redis_available_now():
        return None

    async def _job() -> Optional[Dict[str, Any]]:
        redis = get_redis_client()
        raw_last = await redis.lindex(key, -1)

        if raw_last:
            last = json.loads(raw_last)
            if int(last.get("t", -1)) == bucket:
                # 同一根 K 线：high 取大、low 取小、close 取最新，open 保持不变
                bar = {
                    "t": bucket,
                    "o": last["o"],
                    "h": str(max(to_decimal(last["h"]), value)),
                    "l": str(min(to_decimal(last["l"]), value)),
                    "c": str(value),
                }
                await redis.lset(key, -1, json.dumps(bar, ensure_ascii=False))
                return bar

        # 新的一根 K 线：四个价格都从当前 tick 起算
        bar = {"t": bucket, "o": str(value), "h": str(value), "l": str(value), "c": str(value)}
        pipe = redis.pipeline()
        pipe.rpush(key, json.dumps(bar, ensure_ascii=False))
        pipe.ltrim(key, -KLINE_MAX_BARS, -1)
        await pipe.execute()
        return bar

    # 读-改-写必须串行（见文件头说明），因此锁在 run_redis_task 外面：
    # 首次失败后熔断生效，后续调用会走上面的快路径 / 在锁内立即跳过。
    # allow_probe=False —— K 线追加在 tick 热路径上，不当探针。
    async with _get_kline_lock():
        return await run_redis_task(_job, label="market.append_kline", fallback=None, allow_probe=False)


# ===========================================================================
# K 线：聚合与读取
# ===========================================================================
def aggregate_bars(base_bars: Sequence[Dict[str, Any]], period: str) -> List[Dict[str, Any]]:
    """把基础周期 K 线聚合成更长周期（纯函数，便于单测）。

    规则：每个时间桶内 open 取首根、high 取最大、low 取最小、close 取末根。

    :param base_bars: 基础周期 K 线，按时间升序
    :param period:    目标周期
    :return: 聚合后的 K 线列表（升序）
    """
    buckets: Dict[int, Dict[str, Any]] = {}
    order: List[int] = []

    for bar in base_bars:
        stamp = int(bar["t"])
        bucket = bucket_start(stamp, period)
        if bucket not in buckets:
            buckets[bucket] = {"t": bucket, "o": bar["o"], "h": bar["h"], "l": bar["l"], "c": bar["c"]}
            order.append(bucket)
            continue
        target = buckets[bucket]
        target["h"] = str(max(to_decimal(target["h"]), to_decimal(bar["h"])))
        target["l"] = str(min(to_decimal(target["l"]), to_decimal(bar["l"])))
        target["c"] = bar["c"]

    return [buckets[bucket] for bucket in order]


async def get_kline(
    symbol: str,
    period: Optional[str] = None,
    limit: int = DEFAULT_KLINE_LIMIT,
) -> List[Dict[str, Any]]:
    """读取 K 线（按时间**升序**，最后一个元素为尚未收线的当前 K 线）。

    :param symbol: 品种代码
    :param period: 周期；None 表示基础周期 1m
    :param limit:  返回根数上限（不超过 KLINE_MAX_BARS）
    :return: [{"t": int(ms), "o": Decimal, "h": Decimal, "l": Decimal, "c": Decimal}, ...]

    长周期不落库：读基础周期后现场聚合（见文件头说明）。
    Redis 不可用时返回空列表，而不是抛异常 —— 前端拿到空 K 线可自行重试。
    """
    _require_symbol(symbol)
    target_period = normalize_period(period)
    size = max(1, min(int(limit), MAX_KLINE_LIMIT))

    base_key = RedisKeys.market_kline(symbol, KLINE_BASE_PERIOD)

    async def _job() -> List[str]:
        redis = get_redis_client()

        if target_period == KLINE_BASE_PERIOD:
            return list(await redis.lrange(base_key, -size, -1))

        # 需要多少根 1m 才能聚出 size 根目标周期：多取一根，避免边界处缺一根
        ratio = period_seconds(target_period) // period_seconds(KLINE_BASE_PERIOD)
        need = min(size * ratio + ratio, KLINE_MAX_BARS)
        raw_rows = list(await redis.lrange(base_key, -need, -1))
        aggregated = aggregate_bars([json.loads(item) for item in raw_rows], target_period)
        return [json.dumps(bar) for bar in aggregated][-size:]

    # Redis 不可用时返回空列表（而不是抛异常）—— 前端拿到空 K 线可自行重试；
    # 同时经熔断保护，不会每个请求都去等 2s。
    raw = await run_redis_task(_job, label="market.get_kline", fallback=None)
    if raw is None:
        return []

    bars: List[Dict[str, Any]] = []
    for item in raw:
        try:
            parsed = json.loads(item)
            bars.append(
                {
                    "t": int(parsed["t"]),
                    "o": to_decimal(parsed["o"]),
                    "h": to_decimal(parsed["h"]),
                    "l": to_decimal(parsed["l"]),
                    "c": to_decimal(parsed["c"]),
                }
            )
        except (KeyError, ValueError, TypeError, json.JSONDecodeError):
            # 跳过损坏的 K 线，不让一条坏数据毁掉整个请求
            continue

    return bars


def to_lightweight_bars(bars: Sequence[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    """把 K 线转成 TradingView Lightweight Charts 需要的格式。

    Lightweight Charts 要求：{time: 秒级 UTC, open, high, low, close}，
    其中 time 是**秒**（不是毫秒），且四个价格必须是数值（不是字符串）。

    设计文档未定义成交量，故不输出 volume 字段。
    """
    return [
        {
            "time": int(bar["t"]) // 1000,
            "open": float(to_decimal(bar["o"])),
            "high": float(to_decimal(bar["h"])),
            "low": float(to_decimal(bar["l"])),
            "close": float(to_decimal(bar["c"])),
        }
        for bar in bars
    ]

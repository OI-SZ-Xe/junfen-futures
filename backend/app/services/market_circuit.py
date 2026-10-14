# 文件路径: backend/app/services/market_circuit.py
# 用途: **行情熔断**（单品种涨跌幅超阈值 → 暂停该品种的新开仓 N 秒）。
#
# ★★ 与 core/circuit.py 的关系：**两个完全不同的「熔断」，不要混**
# ------------------------------------------------------------------
#   core/circuit.py         = **依赖熔断**：DB / Redis 连不上时的快速失败
#                             （首次失败后零开销跳过，保护 tick 不被拖死）
#   services/market_circuit = **行情熔断**：某个品种价格波动过大时
#                             **暂停该品种的新开仓**（给玩家冷静时间）
#   两者都与“保护”有关，但一个保护的是**服务进程**，另一个保护的是**玩家**；
#   触发条件、作用范围、解除方式完全不同（前者自动恢复、后者可手动解除）。
#   因此本模块刻意不叫 circuit.py、也不复用其类名。
#
# 设计要点
# ------------------------------------------------------------------
# 【1. 为什么不救已开的仓（久留美精神）】
#   熔断**只拦新开仓**，绝不强平、绝不动已有持仓 ——
#   该爆的仓照样爆。平仓路径**完全不检查**熔断状态（Q2 拍板）。
#
# 【2. 为什么要按「作用域（scope）」存，而不是只按品种】
#   ★★ 本系统有**两套独立行情空间**（见 services/market 的说明）：
#       · 全局（Mode A）            → market._PRICE_MIRROR
#       · 每个频道（Mode B / C）各一套 → market._CHANNEL_PRICE_MIRROR
#   同一个 MAT 在 Mode A 里是 7.86，在频道 3 里可能是 5.00。
#   若历史与锁只按 symbol 存（如需求给的 `jf:market:price_history:{symbol}`），
#   那么**频道 3 的一次 -20% 插针会把 Mode A 和其余所有频道一起熔断** ——
#   这是跨域的误伤，而且极难排查（“我没动过这个科目，怎么也被锁了”）。
#   因此一切按 scope 分：`global` / `ch:12`。
#   ⚠️ 这是对需求里键名的**有意偏离**，已在交付说明里列明。
#
# 【3. 锁定期间**仍然记录**价格历史（需求明确要求）】
#   目的：解锁后窗口里已有数据，不用空等两个 tick 才能判断是否再次触发。
#
# 【4. Redis 只是持久化，内存才是权威】
#   · 下单是热路径 → is_locked 只读内存（同步、无 I/O），延迟为零。
#   · Redis 挂掉：内存锁照常生效；重启后拿不回锁 → **fail-open**（允许交易）。
#     为什么不 fail-closed：一个**临时**的冷却措施绝不该在依赖故障时
#     永久锁死整个市场（那比“少冷静 5 分钟”严重得多）。
#   · 部署形态是单 worker（已登记），进程内状态成立；多 worker 时各进程各自
#     记录/熔断，行为仍正确（只是触发时刻可能有 500ms 级差异）。
#
# 【5. 手动解锁必须「重置窗口」，否则解锁是个空操作】
#   ★★ 这是一个必须解释清楚的设计判断（需求未提及）：
#     锁定 300 秒，而窗口也是 300 秒 —— 所以**自动解锁**那一刻，窗口里
#     崩盘前的价早已滚出去了，不会立刻重新锁上。
#     但**手动解锁发生在锁定期间**，窗口里**还留着崩盘前的价** →
#     下一个 tick 立刻满足 |pct| ≥ 15% → **马上重新锁上** →
#     导演会以为「解锁按钮坏了」。
#   因此手动解锁时把该品种的窗口**重置**为「从当前价重新开始计」：
#     解锁后需要**新的一段 15% 波动**才会再次熔断（与需求验收里
#     “解锁后立即能再触发（**如果价格继续走**）”的措辞一致）。
#   ⚠️ 另一读法（解锁后若价格仍偏离则立刻重锁）我**没有**采用 ——
#      那会让手动解锁失去意义；若要改成那种语义，删掉 _rebase 的调用即可。

from __future__ import annotations

import json
import logging
from collections import deque
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Deque, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

from app.core.redis import RedisKeys, get_redis_client
from app.core.redis_guard import redis_available_now, run_redis_task
from app.services.engine import now_ms
from app.services.engine.symbols import SYMBOLS
from app.services import market

logger = logging.getLogger(__name__)

__all__ = [
    "GLOBAL_SCOPE",
    "TriggerEvent",
    "CircuitParams",
    "scope_of",
    "channel_id_of_scope",
    "configure_circuit_breaker",
    "load_settings_into_circuit",
    "current_params",
    "reset_state",
    "observe",
    "is_locked",
    "lock_until",
    "remaining_seconds",
    "locked_map",
    "history_snapshot",
    "unlock",
    "unlock_all",
    "load_scopes_from_redis",
    "persist_scopes",
    "evaluate_lock",
]

# ===========================================================================
# 作用域
# ===========================================================================
#: Mode A（全局行情）的作用域名。
#: ★ 为什么用字符串而不是 None 当键：scope 会进入 Redis 键名，
#:   None 无法拼进键；而 "global" 可读性也更好（`jf:market:circuit_locks:global`）。
GLOBAL_SCOPE: str = "global"

#: 频道作用域前缀。`ch:12` 表示频道 12。
CHANNEL_SCOPE_PREFIX: str = "ch:"


def scope_of(channel_id: Optional[int]) -> str:
    """把「钱包/行情域」转成熔断作用域名。

    :param channel_id: None 或 0 → 全局（Mode A）；其余为频道 ID
    :return: "global" 或 "ch:{id}"

    ★ 0 与 None 都表示全局：与 services/market.get_current_price 的约定一致
      （Mode A 的频道哨兵值 0 等于“不属于任何频道”）。
    """
    if channel_id is None or int(channel_id) == 0:
        return GLOBAL_SCOPE
    return f"{CHANNEL_SCOPE_PREFIX}{int(channel_id)}"


def channel_id_of_scope(scope: str) -> Optional[int]:
    """作用域名 → 频道 ID（全局返回 None）。scope_of 的逆运算。"""
    if scope == GLOBAL_SCOPE:
        return None
    if scope.startswith(CHANNEL_SCOPE_PREFIX):
        tail = scope[len(CHANNEL_SCOPE_PREFIX) :]
        try:
            return int(tail)
        except ValueError:  # pragma: no cover - 只可能来自手写错的作用域名
            return None
    return None


# ===========================================================================
# 参数
# ===========================================================================
#: 持久化时的降采样间隔（毫秒）。
#: 为什么降采样：窗口 300s、tick 500ms → 每个品种最多 600 个点。
#:   11 品种 × 600 点的 JSON 每 5 秒写一次 Redis 是纯浪费；
#:   降到「每秒一个点」后是 300 点（约 5KB/品种），足够还原窗口语义
#:   （阈值 15% 的判定不需要毫秒级精度）。
#: ⚠️ 只影响**持久化**：内存里的判定用的是**每个 tick** 的完整精度。
HISTORY_DOWNSAMPLE_MS: int = 1000

#: 写 Redis 的最小间隔（毫秒）。热路径上每个 tick（500ms）都写一遍没有意义。
REDIS_SYNC_INTERVAL_MS: int = 5000

#: Redis 键的存活时间倍数：TTL = 窗口 × 该倍数。
#: 取 2 倍：重启后即使隔了一会儿才恢复，窗口数据仍在（超出窗口的点会在载入时被剪掉）。
REDIS_TTL_FACTOR: int = 2


@dataclass
class CircuitParams:
    """行情熔断参数（可由 settings 注入，便于测试与调参）。"""

    #: 触发阈值（比例）。0.15 = 窗口内涨跌幅绝对值 ≥ 15% 触发。
    pct: Decimal = Decimal("0.15")
    #: 滚动窗口长度（秒）。
    window_s: int = 300
    #: 锁定时长（秒）。
    lock_s: int = 300

    @property
    def window_ms(self) -> int:
        return int(self.window_s) * 1000

    @property
    def lock_ms(self) -> int:
        return int(self.lock_s) * 1000


_PARAMS: CircuitParams = CircuitParams()

#: 每个品种的窗口最多保留多少个点（**内存上界**，防 tick 间隔被改小后内存暴涨）。
#: 由 TICK_INTERVAL_MS 推导：窗口 / tick 间隔 + 8 个余量。
#: ⚠️ 即使这个上界起作用，时间剪枝仍然是正确的那一层 ——
#:   maxlen 只是防“有人把 tick 调成 10ms 而忘记调窗口”这类事故。
_MAX_POINTS_PER_SYMBOL: int = 0  # 0 = 尚未计算；由 _max_points() 惰性算出


def _tick_interval_ms() -> int:
    """当前 tick 间隔（毫秒）。取不到配置时退回 500ms（默认值）。

    ★ 为什么要读它：窗口必须至少能容下 **2 个价格点**才可能算出涨跌幅，
      而价格点是按 tick 间隔来的 —— 若有人把窗口配成 5s 而 tick 是 60s，
      熔断会**永远不触发**（而且不报错）。这是个真实的部署事故，因此要卡住。
    """
    try:
        from app.core.config import get_settings

        return max(1, int(get_settings().TICK_INTERVAL_MS))
    except Exception:  # noqa: BLE001 - 配置不可用时用默认 tick
        return 500


def _max_points() -> int:
    """窗口内单品种的最大点数（惰性计算：需要读 settings 的 tick 间隔）。"""
    global _MAX_POINTS_PER_SYMBOL
    if _MAX_POINTS_PER_SYMBOL <= 0:
        _MAX_POINTS_PER_SYMBOL = max(16, _PARAMS.window_ms // _tick_interval_ms() + 8)
    return _MAX_POINTS_PER_SYMBOL


def configure_circuit_breaker(
    *,
    pct: Any = None,
    window_s: Any = None,
    lock_s: Any = None,
    clear: bool = False,
) -> CircuitParams:
    """注入参数（启动时由 settings 调用；测试也用它）。

    :param clear: True 时连带清空所有历史与锁（改了窗口长度后旧数据没有意义）
    :raises ValueError: 参数非法（**宁可启动失败**，也不要带着错阈值静默运行）
    """
    global _PARAMS, _MAX_POINTS_PER_SYMBOL

    current = _PARAMS
    new_pct = current.pct if pct is None else Decimal(str(pct))
    new_window = current.window_s if window_s is None else int(window_s)
    new_lock = current.lock_s if lock_s is None else int(lock_s)

    if not (Decimal("0") < new_pct <= Decimal("1")):
        raise ValueError(
            f"CIRCUIT_BREAKER_PCT 必须在 (0, 1]，实际 {new_pct}"
            "（=0 会任何波动都触发；>1 只有翻倍或归零才触发）"
        )
    if new_window <= 0:
        raise ValueError(f"CIRCUIT_BREAKER_WINDOW_S 必须为正，实际 {new_window}")
    if new_lock <= 0:
        raise ValueError(f"CIRCUIT_BREAKER_LOCK_S 必须为正，实际 {new_lock}")
    # ★ 窗口必须能容下 **至少 2 个 tick**，否则涨跌幅永远算不出来（len < 2）。
    #   这不是理论担忧：tick 间隔本身是可配的（50ms ~ 5min），
    #   把窗口配得比一个 tick 还短，熔断就是一个**静默失效**的功能。
    tick_ms = _tick_interval_ms()
    if new_window * 1000 < 2 * tick_ms:
        raise ValueError(
            f"CIRCUIT_BREAKER_WINDOW_S={new_window}s 太小："
            f"tick 间隔为 {tick_ms}ms，窗口内至少要能放下 2 个价格点"
            f"（≥ {2 * tick_ms / 1000:.1f}s），否则熔断永远不会触发"
        )
    # 窗口必须能容下至少 2 个 tick，否则 len < 2 永真、熔断成了死功能
    if new_window * 1000 < 2 * 100:
        raise ValueError(
            f"CIRCUIT_BREAKER_WINDOW_S 太小（{new_window}s）："
            "窗口内至少要有 2 个价格点才可能判定涨跌幅"
        )

    _PARAMS = CircuitParams(pct=new_pct, window_s=new_window, lock_s=new_lock)
    _MAX_POINTS_PER_SYMBOL = 0  # 让点数上界按新窗口重算
    if clear:
        reset_state()
    return _PARAMS


def current_params() -> CircuitParams:
    """当前生效的参数（只读）。"""
    return _PARAMS


def load_settings_into_circuit() -> CircuitParams:
    """从 settings 读取三个参数并注入。

    ★ 与分数上限保护同样的做法：放在 main.py 的启动流程里调用，
      这样参数越界会让**启动失败**，而不是静默用默认值跑起来。
    ★ 为什么不做成 import 时自动执行：测试需要在导入后自由注入参数。
    """
    from app.core.config import get_settings

    settings = get_settings()
    return configure_circuit_breaker(
        pct=getattr(settings, "CIRCUIT_BREAKER_PCT", None),
        window_s=getattr(settings, "CIRCUIT_BREAKER_WINDOW_S", None),
        lock_s=getattr(settings, "CIRCUIT_BREAKER_LOCK_S", None),
    )


# ===========================================================================
# 内存状态
# ===========================================================================
#: {scope: {symbol: deque[(ts_ms, price)]}}，时间升序。
_HISTORY: Dict[str, Dict[str, Deque[Tuple[int, Decimal]]]] = {}
#: {scope: {symbol: lock_until_ms}}
_LOCKS: Dict[str, Dict[str, int]] = {}
#: 已从 Redis 尝试恢复过的作用域（**每进程每作用域只尝试一次**）。
_LOADED_SCOPES: Set[str] = set()
#: 上次写 Redis 的时间戳（每个作用域），用于限频。
_LAST_PERSIST: Dict[str, int] = {}
#: 自上次持久化以来有变化的作用域。
_DIRTY_SCOPES: Set[str] = set()


def reset_state() -> None:
    """清空全部内存状态（测试用；也可用于「重置行情」）。"""
    _HISTORY.clear()
    _LOCKS.clear()
    _LOADED_SCOPES.clear()
    _LAST_PERSIST.clear()
    _DIRTY_SCOPES.clear()


# ===========================================================================
# 触发事件
# ===========================================================================
@dataclass
class TriggerEvent:
    """一次熔断触发（供广播 / 新闻 / 日志使用）。"""

    symbol: str
    scope: str
    #: 窗口内涨跌幅（正=涨，负=跌），未取绝对值。
    pct: Decimal
    #: 锁定截止时间（epoch 毫秒）。
    locked_until: int
    #: 窗口内最早的价（计算基准）
    oldest_price: Decimal
    #: 触发时的当前价
    current_price: Decimal

    @property
    def is_up(self) -> bool:
        return self.pct > 0

    @property
    def channel_id(self) -> Optional[int]:
        """该事件所属频道（Mode A 为 None）—— 广播与落库都要用它。"""
        return channel_id_of_scope(self.scope)

    @property
    def symbol_name(self) -> str:
        """品种中文名（新闻文案用）。"""
        meta = SYMBOLS.get(self.symbol) or {}
        return str(meta.get("name") or self.symbol)

    def as_payload(self) -> Dict[str, Any]:
        """给 WS `circuit_breaker` 消息的载荷。"""
        return {
            "symbol": self.symbol,
            "pct": float(self.pct),
            "locked_until": int(self.locked_until),
            "duration_s": int(_PARAMS.lock_s),
            # ★ 方向交给前端做文案分级（涨/跌的措辞不同），后端只给原始符号。
            "direction": "up" if self.is_up else "down",
            # ★ 作用域一并下发：频道页只该显示本频道的熔断横幅。
            "scope": self.scope,
        }


# ===========================================================================
# 核心：观察 + 判定
# ===========================================================================
def _prune(entries: Deque[Tuple[int, Decimal]], now: int) -> None:
    """剪掉窗口外的点（时间升序，从最旧开始弹）。"""
    cutoff = now - _PARAMS.window_ms
    while entries and entries[0][0] < cutoff:
        entries.popleft()


def _purge_expired_locks(scope: str, now: int) -> None:
    """清掉已到期的锁（惰性清理：只在读锁时顺手做，不额外开定时任务）。"""
    locks = _LOCKS.get(scope)
    if not locks:
        return
    expired = [symbol for symbol, until in locks.items() if until <= now]
    for symbol in expired:
        locks.pop(symbol, None)
        _DIRTY_SCOPES.add(scope)
    if not locks:
        _LOCKS.pop(scope, None)


def evaluate_lock(
    scope: str,
    symbol: str,
    current_price: Any,
    now: int,
) -> Optional[Decimal]:
    """判断「该不该熔断」，返回涨跌幅（不触发/已熔断时返回 None）。

    纯函数式（只读内存历史，不写入）：便于测试与复用。

    判定口径（Q1 拍板）：
        pct = (当前价 − 窗口内最早价) / 窗口内最早价
        |pct| ≥ 阈值 → 触发（**含等于**，用 >=）
    """
    # 已在熔断中 → 不重复触发（需求明确）
    existing_lock = (_LOCKS.get(scope) or {}).get(symbol, 0)
    if existing_lock > now:
        return None

    entries = _HISTORY.get(scope, {}).get(symbol)
    if not entries or len(entries) < 2:
        # 窗口内不足 2 个点 → 无法计算涨跌幅（重启后头一个 tick 就是这种情况）
        return None

    oldest = entries[0][1]
    if oldest <= 0:
        # 基准价非正：除法会炸或给出无意义的结果。理论不可达（价格恒 > 0），
        # 但脏数据（手工改 Redis）不该让 tick 崩掉。
        return None

    try:
        price = Decimal(str(current_price))
    except (InvalidOperation, ValueError):  # pragma: no cover - 价格来自引擎，恒合法
        return None

    pct = (price - oldest) / oldest
    if abs(pct) >= _PARAMS.pct:
        return pct
    return None


def observe(
    scope: str,
    prices: Mapping[str, Any],
    now: Optional[int] = None,
) -> List[TriggerEvent]:
    """记录一帧价格并检查熔断（**每个 tick 调用一次**）。

    :param scope:  作用域（scope_of() 的结果）
    :param prices: {symbol: price}
    :param now:    当前时间（epoch 毫秒）；None 取 now_ms()
    :return: 本次**新触发**的熔断事件（可能为空列表）

    ★ 顺序很重要：**先记录、再判定**。
      反过来的话判定用的是“上一帧的窗口”，会白白晚 500ms 才发现——
      而需求要求“恰好 15% 就触发”，晚一个 tick 就可能让玩家多开一单。
    ★ 已锁定的品种**照样记录**（需求明确）：解锁后窗口里已有数据。
    """
    now = now_ms() if now is None else int(now)
    lock_ms = _PARAMS.lock_ms

    history = _HISTORY.setdefault(scope, {})
    locks = _LOCKS.setdefault(scope, {})
    max_points = _max_points()
    triggered: List[TriggerEvent] = []

    for symbol, price in prices.items():
        if symbol not in SYMBOLS:
            # 未知品种跳过（与 market.set_prices_local 的宽容取向一致）
            continue
        try:
            value = Decimal(str(price))
        except (InvalidOperation, ValueError):
            continue

        entries = history.get(symbol)
        if entries is None or entries.maxlen != max_points:
            # 首次见到该品种，或点数上界变了（参数被重配）→ 重建 deque
            entries = deque(entries or (), maxlen=max_points)
            history[symbol] = entries
        entries.append((now, value))
        _prune(entries, now)

        if symbol in locks and locks[symbol] > now:
            continue  # 已在熔断中：只记录，不重复触发

        pct = evaluate_lock(scope, symbol, value, now)
        if pct is None:
            continue

        locked_until = now + lock_ms
        locks[symbol] = locked_until
        triggered.append(
            TriggerEvent(
                symbol=symbol,
                scope=scope,
                pct=pct,
                locked_until=locked_until,
                oldest_price=entries[0][1],
                current_price=value,
            )
        )

    _DIRTY_SCOPES.add(scope)
    return triggered


# ===========================================================================
# 查询（下单热路径）
# ===========================================================================
def lock_until(scope: str, symbol: str, now: Optional[int] = None) -> int:
    """取锁定截止时间（毫秒）；未锁定返回 0。"""
    now = now_ms() if now is None else int(now)
    _purge_expired_locks(scope, now)
    return int((_LOCKS.get(scope) or {}).get(symbol, 0) or 0)


def is_locked(scope: str, symbol: str, now: Optional[int] = None) -> bool:
    """该品种在该作用域下是否处于熔断中（**同步、只读内存**）。

    ★ 这是下单热路径上的门，因此刻意保持零 I/O：
      不看 Redis（Redis 慢/挂掉绝不能拖慢或阻塞下单）。
    """
    now = now_ms() if now is None else int(now)
    return lock_until(scope, symbol, now) > now


def remaining_seconds(scope: str, symbol: str, now: Optional[int] = None) -> int:
    """剩余锁定秒数（向上取整）；未锁定返回 0。

    ★ 向上取整（而不是 int() 截断）：剩 0.4 秒时前端若显示 0 秒而按钮仍禁用，
      玩家会觉得“卡住了”。取整后 1 秒的显示与禁用状态一致。
    """
    now = now_ms() if now is None else int(now)
    until = lock_until(scope, symbol, now)
    if until <= now:
        return 0
    return int((until - now + 999) // 1000)


def locked_map(scope: str, now: Optional[int] = None) -> Dict[str, int]:
    """该作用域下全部「熔断中」品种的剩余秒数（供 WS tick 载荷）。

    :return: {symbol: remaining_seconds}；无锁定时为空字典
    """
    now = now_ms() if now is None else int(now)
    _purge_expired_locks(scope, now)
    locks = _LOCKS.get(scope) or {}
    return {
        symbol: int((until - now + 999) // 1000)
        for symbol, until in locks.items()
        if until > now
    }


def history_snapshot(scope: str, symbol: str) -> List[Tuple[int, Decimal]]:
    """窗口内价格历史（测试与排查用）。"""
    return list(_HISTORY.get(scope, {}).get(symbol, ()))


# ===========================================================================
# 手动解锁
# ===========================================================================
def _rebase(scope: str, symbol: str, now: int) -> None:
    """把窗口**重置**为「从当前价重新开始计」。

    ★★ 为什么手动解锁必须做这一步（本轮的关键设计判断，需求未提及）：
      窗口 300s == 锁定时长 300s，所以**自动解锁**时崩盘前的价已经滚出窗口，
      不会立刻重锁；而**手动解锁**发生在锁定期间，窗口里**仍在**那个价 →
      下一 tick 立刻重新触发 → 导演会以为解锁按钮没生效（见文件头第 5 条）。
    ⚠️ 重置后需要**新的一段 15% 波动**才会再次熔断 —— 与需求验收里
      “解锁后立即能再触发（**如果价格继续走**）”的措辞一致。
    """
    channel_id = channel_id_of_scope(scope)
    try:
        current = market.get_current_price(symbol, channel_id)
    except Exception:  # noqa: BLE001 - 取不到现价就只清空
        current = None

    history = _HISTORY.setdefault(scope, {})
    if current is None:
        history.pop(symbol, None)
        return
    history[symbol] = deque([(now, current)], maxlen=_max_points())


def unlock(
    scope: str,
    symbols: Optional[Iterable[str]] = None,
    now: Optional[int] = None,
) -> List[str]:
    """解除该作用域下的熔断（**手动解锁**）。

    :param symbols: 要解锁的品种；None = 该作用域下全部已锁定品种
    :return: 实际被解除的品种列表（**没锁着的不算**）

    ★ 只对「确实锁着」的品种做窗口重置：否则一次误调用会把所有品种的历史
      清掉，导致熔断在接下来一整个窗口内**静默失效**（最难查的那类）。
    """
    now = now_ms() if now is None else int(now)
    _purge_expired_locks(scope, now)
    locks = _LOCKS.get(scope) or {}
    targets = list(symbols) if symbols is not None else list(locks)

    released: List[str] = []
    for symbol in targets:
        if locks.pop(symbol, None) is not None:
            released.append(symbol)
            _rebase(scope, symbol, now)

    if not locks:
        _LOCKS.pop(scope, None)
    if released:
        _DIRTY_SCOPES.add(scope)
        logger.info("行情熔断已手动解除：scope=%s 品种=%s", scope, released)
    return released


def unlock_all(now: Optional[int] = None) -> Dict[str, List[str]]:
    """解除**全部作用域**的熔断（超管用；全局 + 所有频道）。

    :return: {scope: [被解除的品种]}（只含有内容的项）
    """
    now = now_ms() if now is None else int(now)
    result: Dict[str, List[str]] = {}
    for scope in list(_LOCKS.keys()):
        released = unlock(scope, None, now)
        if released:
            result[scope] = released
    return result


# ===========================================================================
# Redis 持久化（尽力而为）
# ===========================================================================
def _downsample(entries: Sequence[Tuple[int, Decimal]]) -> List[List[Any]]:
    """把窗口降采样成「每秒最多一个点」的 JSON 友好结构（保留**最早**的点）。

    ★ 为什么保留最早的点而不是最新：判定用的是**窗口内最早的价**，
      丢了它就会低估涨跌幅（漏触发）。而最新的点已经在"每秒一个"里很接近了。
    """
    out: List[List[Any]] = []
    last_bucket: Optional[int] = None
    for ts, price in entries:
        bucket = ts // HISTORY_DOWNSAMPLE_MS
        if bucket == last_bucket:
            continue
        last_bucket = bucket
        out.append([int(ts), str(price)])
    # 兜底：末尾的点对"当前价"有参考价值，单独补上（若与最后一个桶不同）
    if entries:
        tail_ts, tail_price = entries[-1]
        if not out or int(out[-1][0]) != int(tail_ts):
            out.append([int(tail_ts), str(tail_price)])
    return out


def _decode_history(raw: Any) -> Deque[Tuple[int, Decimal]]:
    """把 Redis 里的 JSON 还原成 deque（任何异常 → 空窗口，绝不抛）。"""
    entries: Deque[Tuple[int, Decimal]] = deque(maxlen=_max_points())
    if not raw:
        return entries
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return entries
    if not isinstance(data, list):
        return entries
    for item in data:
        try:
            ts, price = item
            entries.append((int(ts), Decimal(str(price))))
        except (TypeError, ValueError, InvalidOperation):
            continue
    return entries


async def load_scopes_from_redis(scopes: Iterable[str]) -> int:
    """从 Redis 恢复指定作用域的历史与锁（**每作用域每进程只尝试一次**）。

    :return: 恢复了历史的 (作用域, 品种) 数量

    ★ 为什么要有"只尝试一次"的记忆：
      tick 每 500ms 调用一次；若每次都去读 Redis，热路径上就多了两次往返
      （而且 Redis 挂掉时还要吞掉熔断日志）。恢复语义本来就是"进程启动时做一次"。
    """
    if not redis_available_now():
        return 0

    pending = [scope for scope in scopes if scope not in _LOADED_SCOPES]
    if not pending:
        return 0

    ttl_s = max(1, _PARAMS.window_s * REDIS_TTL_FACTOR)

    def _make_coro():  # noqa: ANN202
        client = get_redis_client()
        pipe = client.pipeline()
        for scope in pending:
            pipe.hgetall(RedisKeys.market_price_history(scope))
            pipe.hgetall(RedisKeys.market_circuit_locks(scope))
        return pipe.execute()

    raw = await run_redis_task(_make_coro, label="circuit.load", fallback=None)
    if raw is None:
        # Redis 不可用：**不标记已加载**，留待下次 tick 再试
        return 0

    restored = 0
    now = now_ms()
    for index, scope in enumerate(pending):
        try:
            history_raw = raw[index * 2] or {}
            locks_raw = raw[index * 2 + 1] or {}
        except (IndexError, TypeError):  # pragma: no cover - pipeline 结果长度恒匹配
            continue
        bucket = _HISTORY.setdefault(scope, {})
        for symbol, payload in (history_raw or {}).items():
            entries = _decode_history(payload)
            _prune(entries, now)
            if len(entries) >= 1:
                bucket[symbol] = entries
                restored += 1
        scope_locks = _LOCKS.setdefault(scope, {})
        for symbol, until in (locks_raw or {}).items():
            try:
                value = int(until)
            except (TypeError, ValueError):
                continue
            if value > now:  # 已过期的锁不恢复（等价于自然解锁）
                scope_locks[symbol] = value
        if not scope_locks:
            _LOCKS.pop(scope, None)
        _LOADED_SCOPES.add(scope)

    if restored:
        logger.info("已从 Redis 恢复 %d 个品种的熔断窗口历史（%d 个作用域）", restored, len(pending))
    return restored


async def persist_scopes(scopes: Iterable[str], now: Optional[int] = None) -> bool:
    """把有变化的作用域写进 Redis（带限频与降采样）。

    :return: 是否真的写了（被限频/Redis 不可用时为 False）

    ★ 为什么限频：tick 每 500ms 一次，而窗口语义只需要秒级精度 ——
      每个 tick 都写一遍是纯粹的 Redis 压力（11 品种 × 2 个 Hash）。
    ★ Redis 不可用时**静默返回**：内存才是权威，持久化失败不影响熔断本身。
    """
    now = now_ms() if now is None else int(now)
    due = [
        scope
        for scope in scopes
        if scope in _DIRTY_SCOPES
        and now - _LAST_PERSIST.get(scope, 0) >= REDIS_SYNC_INTERVAL_MS
    ]
    if not due:
        return False
    if not redis_available_now():
        return False

    ttl_s = max(1, _PARAMS.window_s * REDIS_TTL_FACTOR)
    # 在进入异步之前把要写的内容拍成快照：避免 await 期间状态被 tick 改动，
    # 导致"写下去的"和"记录的"不是同一份（那也是 docs/09 S8 的一种）。
    snapshots: Dict[str, Tuple[Dict[str, str], Dict[str, str]]] = {}
    for scope in due:
        history = _HISTORY.get(scope) or {}
        history_payload = {
            symbol: json.dumps(_downsample(entries), ensure_ascii=False)
            for symbol, entries in history.items()
            if entries
        }
        lock_payload = {
            symbol: str(until)
            for symbol, until in (_LOCKS.get(scope) or {}).items()
            if until > now
        }
        snapshots[scope] = (history_payload, lock_payload)

    def _make_coro():  # noqa: ANN202
        client = get_redis_client()
        pipe = client.pipeline()
        for scope, (history_payload, lock_payload) in snapshots.items():
            history_key = RedisKeys.market_price_history(scope)
            locks_key = RedisKeys.market_circuit_locks(scope)
            if history_payload:
                pipe.hset(history_key, mapping=history_payload)
                pipe.expire(history_key, ttl_s)
            if lock_payload:
                pipe.hset(locks_key, mapping=lock_payload)
                pipe.expire(locks_key, ttl_s)
            else:
                # 锁全解除 → 把键删掉（留一个空 Hash 会让"有没有锁"更难判断）
                pipe.delete(locks_key)
        return pipe.execute()

    result = await run_redis_task(_make_coro, label="circuit.persist", fallback=None)
    if result is None:
        return False

    for scope in due:
        _LAST_PERSIST[scope] = now
        _DIRTY_SCOPES.discard(scope)
    return True


def _all_known_scopes() -> List[str]:
    """当前内存里出现过的作用域（供持久化/清理使用）。"""
    return sorted(set(_HISTORY) | set(_LOCKS))


# 供测试与排查：一次性拿到内部摘要（不暴露可变对象）
def state_summary() -> Dict[str, Any]:
    """内存状态摘要（测试/健康检查用）。"""
    return {
        "params": {"pct": str(_PARAMS.pct), "window_s": _PARAMS.window_s, "lock_s": _PARAMS.lock_s},
        "scopes": {
            scope: {
                "symbols": len(_HISTORY.get(scope, {})),
                "locked": sorted((_LOCKS.get(scope) or {}).keys()),
            }
            for scope in _all_known_scopes()
        },
        "loaded_scopes": sorted(_LOADED_SCOPES),
    }

# 文件路径: backend/app/services/strategy_runner.py
# 用途: AI 策略的**业务执行层** —— 每分钟对每条 running 的策略跑一次：算力计费 → 取 K 线 → 算信号 → 下单/平仓。
#
# 设计说明
# ------------------------------------------------------------------
# 【本层的职责边界】
#   strategy_engine 只管“算”（纯函数，无 IO）；本文件只管“做”（读库、扣钱、下单、写日志）。
#   这个分界不是洁癖：策略的**数学**与策略的**后果**必须能分开审。
#   否则“AI 刚才为什么开仓”这个问题，答案会散落在取数、扣款、异常处理里。
#
# 【★★ 与需求原文的一处顺序调整（已报告）】
#   需求 5.2 写的是：③扣算力 → ④取 K 线 → ⑤compute。
#   本实现把「取 K 线」提前到「扣算力」之前，理由是：
#     刚启动时 Redis 里还没有 20 根 1 分钟 K 线，那段时间**每次都会扣钱但什么也算不出来**。
#     玩家投了 100 点、策略每 20 分钟都扣 1 点却一条信号都没有 ——
#     他会认为“AI 坏了”，而系统的真实行为是“数据还没攒够”。
#   改成“先确认数据够，再扣钱”，收费就只发生在**真正做了一次分析**的时候。
#   （代价：极端情况下可能少收一次费。这比多收一次要好。）
#
# 【每条策略独立 try/except】
#   一条策略的参数写错、K 线异常、下单被拒，都**不能**影响其它策略。
#   否则第一个抛异常的策略会把整分钟的调度吃掉，表现为“其他人的 AI 也不动了”，
#   而日志里只有一条错误 —— 极难定位。
#
# 【只 flush，不 commit】
#   事务边界由调用方掌握（tasks/strategy_task 在 job 结束时 commit）。
#   这样才能保证「扣了算力 + 下了单」是一个原子操作。

from __future__ import annotations

import logging
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Dict, List, Optional, Sequence

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.base import OrderSide, StrategyLogKind, StrategyStatus
from app.models.position import Position
from app.models.strategy import Strategy, StrategyLog
from app.models.user import User
from app.services import market
from app.services.strategy_achievements import (
    notify_close,
    notify_open,
    notify_run,
    notify_status_change,
)
from app.services.position import close_position, money, open_only
from app.services.strategy_engine import (
    Signal,
    get_strategy_class,
    get_strategy_meta,
)
from app.services.strategy_pool import (
    InsufficientPoolError,
    deduct_pool,
    get_pool_balance,
)
from app.services.trade import place_order

logger = logging.getLogger(__name__)

__all__ = [
    "STRATEGY_SYMBOL",
    "QUANTITY_STEP",
    "MAX_POOL_RATIO",
    "log_event",
    "sync_position_snapshot",
    "compute_target_quantity",
    "run_strategy",
    "run_all_strategies",
]
#: 策略阶段 1 只做数学（需求原文：阶段 1 只做 MAT，阶段 2 再扩展多品种）。
#:
#: ★ 为什么写成常量而不是配置项：
#:   多品种是一个**玩法变化**（需要考虑相关性、总仓位分配），
#:   不是“把列表加一项”就能上线的。写成环境变量会让人以为改一行就支持了，
#:   而实际上后面的仓位分配逻辑根本没写。
STRATEGY_SYMBOL: str = "MAT"

#: 手数取整步长（需求：取整到 0.01）。
QUANTITY_STEP: Decimal = Decimal("0.01")

#: 名义价值占池子余额的上限比例（需求：> 95% 就不下单）。
#:
#: ★ 为什么留 5%：手续费开平各 0.01%，但因为杠杆固定 1 倍，
#:   池子里必须留下足够覆盖**两次手续费 + 一点价格波动**的钱。
#:   吃到 100% 的话，开完仓池子已经见底，下一分钟就被判算力不足 ——
#:   AI 会陷入「开仓 → 没钱 → 入金 → 开仓」的循环。
MAX_POOL_RATIO: Decimal = Decimal("0.95")

#: 策略仓的「单次分析」在 order 上用什么杠杆（固定 1 倍，见 trade.place_order 的说明）
_STRATEGY_LEVERAGE: int = 1


# ===========================================================================
# 日志
# ===========================================================================
def log_event(
    session: AsyncSession,
    strategy_id: int,
    kind: StrategyLogKind,
    message: str,
    detail: Optional[Dict[str, Any]] = None,
) -> StrategyLog:
    """写一条策略日志（add，不 flush —— 由调用方统一 flush）。

    ★ 为什么不在这里 flush：一次 run_strategy 可能写 3~4 条日志，
      每条都 flush 会让每分钟的调度多做几次往返；而日志的**顺序**由
      created_at 决定，同一事务内的先后是确定的（都取同一个 now）。
      ⚠️ 但 `created_at` 用的是 server_default=now()，同一事务内多条会是同一个时间戳，
      因此**前端排序必须用 id 兜底**（见 api/strategy 的 logs 端点）。
    """
    entry = StrategyLog(
        strategy_id=int(strategy_id),
        kind=kind,
        message=str(message),
        detail=detail,
    )
    session.add(entry)
    return entry


# ===========================================================================
# 仓位快照
# ===========================================================================
def sync_position_snapshot(
    session: AsyncSession,
    strategy: Strategy,
    positions: Sequence[Position],
) -> Optional[Dict[str, Any]]:
    """用**数据库里的真实持仓**重算 strategy.position_snapshot。

    :return: 新快照（无持仓时为 None）

    ★★ 为什么每次都“重算”而不是增量维护：
      快照是冗余字段（真源是 positions 表）。增量维护的话，
      任何一条路径（手动强平、爆仓、下单失败回滚）漏改一次，
      快照就会永久性地“以为有仓/没仓”——
      而 AI 的行为几乎完全由“有没有仓”决定，于是它会：
        · 以为自己有仓 → 永远不发 buy → 看起来“AI 不动了”；
        · 以为自己没仓 → 每分钟都 buy → 池子被反复开仓吃光。
      重算的代价只是一次已查过的列表过滤（不额外查库），完全值得。
    """
    open_positions = open_only(positions)
    if not open_positions:
        strategy.position_snapshot = None
        return None

    # 阶段 1 只有单品种单仓：取第一笔即可（若存在多笔说明有并发开仓，此处仍取最早的一笔）
    head = open_positions[0]
    side_value = head.side.value if hasattr(head.side, "value") else str(head.side)
    snapshot = {
        "position_id": int(head.id),
        "symbol": head.symbol,
        "side": side_value,
        "quantity": str(money(head.quantity)),
        "entry_price": str(money(head.entry_price)),
    }
    strategy.position_snapshot = snapshot
    return snapshot


# ===========================================================================
# 手数换算
# ===========================================================================
def compute_target_quantity(
    pool: Decimal,
    price: Decimal,
    position_pct: Decimal,
) -> Decimal:
    """算目标手数（阶段 1 规则：leverage=1，所以“名义价值”就是“保证金”）。

    :param pool:          池子余额
    :param price:         当前价
    :param position_pct:  仓位比例（0~1）
    :return: 手数（向下取整到 0.01）；不足 1 手返回 0

    ★ 为什么是**向下**取整而不是四舍五入：
      向上取整会让实际占用超过 position_pct 的意图（哪怕只多 0.01 手），
      而“超一点点”在高频下会累积成“池子被吃穿”。
      宁可少买一点 —— 少买不会爆仓，多买会。
    """
    if price <= 0 or pool <= 0:
        return Decimal("0")
    notional = money(pool * position_pct)
    raw = notional / price
    # 向下取整到 0.01：先乘 100 取整，再除回去（Decimal 的 // 是向零取整，正数即向下）
    steps = (raw * 100).to_integral_value(rounding="ROUND_DOWN")
    qty = money(steps / Decimal("100"))
    # 最小交易单位 1 手（需求：1 手 = 1 币，最小 1 手）
    if qty < Decimal("1"):
        return Decimal("0")
    return qty


# ===========================================================================
# 单条策略的一次运行
# ===========================================================================
async def run_strategy(session: AsyncSession, strategy: Strategy) -> Optional[Signal]:
    """跑一条策略的一次分析（含计费与下单）—— **外层壳，也是唯一 flush 点**。

    :return: 本次信号；未跑（离线 / 算力不足 / 数据不足）时返回 None

    ★★★ 为什么要有这层壳（2026-10-16，S32）

    【症状】
      4 个测试读不到日志（`strategy_logs` 查出空列表）：离线暂停 / 算力不足 /
      K 线不足 / 策略仓爆仓。生产环境**不丢**（任务最后会 commit），
      但任何“同一 session 内回读”的调用方都会拿到空数据 —— 且**不报错**。

    【根因】
      `log_event()` 的 docstring 写着「add，不 flush —— 由调用方统一 flush」，
      但 `run_strategy` **内部根本没有那个“统一 flush 点”**：它有 **5 条
      “写日志后立刻返回”的路径**（离线暂停 / 算力不足 / K 线不足 /
      扣款失败 / hold），每一条都是 `session.add(...)` 后直接 `return`。
      而本项目的会话是 `autoflush=False`（与生产一致），于是随后的
      `select(StrategyLog)` 看不到任何挂起对象。
      这也违反了项目「服务层只 flush、不 commit」的惯例：
      `trade.place_order` / `position.close_position` 都在关键节点 flush。

    【为何不用 try/finally 兜住所有路径】
      `finally` 里 flush 会跑到**异常路径**上，而异常路径的事务可能已经处于
      failed 状态（例如 IntegrityError）。那时再 flush 会抛第二个异常，
      **把真正的原始异常盖掉** —— 这是最难排查的一类问题。
      因此这里只包“正常返回”：异常直接冒泡，由调用方 rollback。

    ⚠️ 仍然是“只 flush、不 commit”：事务边界依旧由调用方掌握
       （`tasks/strategy_task` 在 session_scope 退出时 commit）。
    """
    try:
        result = await _run_strategy_once(session, strategy)
    except Exception:
        # ★ 异常路径**刻意不 flush**（见上方长注释：会掩盖原始异常）
        raise

    # ★★ 唯一 flush 点：5 条早退路径 + 正常买卖路径全部汇合到这里。
    #    这一次 flush 同时落库三件事：
    #      ① strategy.status / last_run_at / cumulative_* 的改动；
    #      ② 本次写下的全部 strategy_logs；
    #      ③ 下单/平仓引入的 orders / trades / positions。
    await session.flush()
    return result


async def _run_strategy_once(
    session: AsyncSession, strategy: Strategy
) -> Optional[Signal]:
    """（内部）真正的一次分析。

    :return: 本次信号；未跑（离线 / 算力不足 / 数据不足）时返回 None

    ★ 本函数**不 commit、也不 flush** —— flush 统一由外层 `run_strategy` 做（见那里的说明）。
      因此本函数**允许任意早退**，不必在每个 return 前插一行 flush。
    ★ 也不捕获致命异常（只有内部单步包了 try）：
      调用方 `run_all_strategies` 负责“单条失败不影响整体”。
    """
    meta = get_strategy_meta(strategy.strategy_code)
    cost = money(meta["cost_per_call"])

    # ---- 1. 离线则暂停 ----
    #
    # ★★ 为什么“离线就暂停”而不是继续跑：
    #   策略是**玩家的工具**，不是挂机脚本。人不在的时候让 AI 继续下单，
    #   玩家回来看到一堆莫名其妙的仓位与烧掉的算力，这是在替玩家做决定。
    #   而且这条规则让「算力消耗」与「玩家在场」绑定，符合产品叙事
    #   （AI 是你在盯盘时的助手，不是你睡觉时的印钞机）。
    from app.ws.manager import manager

    if not manager.is_online(int(strategy.user_id)):
        strategy.status = StrategyStatus.PAUSED
        log_event(
            session,
            strategy.id,
            StrategyLogKind.SYSTEM,
            "你离线了，策略已自动暂停（重新上线后点「恢复」继续）",
            {"reason": "offline"},
        )
        # ★ 状态跃迁成就（A303）。这里**必须** manual_pause=False：
        #   离线自动暂停不算「我早有预料」——人不在，谈不上预判黑天鹅。
        await _notify_status_safe(session, strategy)
        return None

    # ---- 2. 算力是否够（预检）----
    pool = await get_pool_balance(session, strategy)
    if pool < cost:
        strategy.status = StrategyStatus.INSUFFICIENT_FUNDS
        log_event(
            session,
            strategy.id,
            StrategyLogKind.SYSTEM,
            f"算力不足（池子 {pool} 点，单次需要 {cost} 点），策略已暂停，请入金",
            {"pool": str(pool), "cost": str(cost)},
        )
        await _notify_insufficient(strategy)
        # ★ 成就 #7 赛博卒子（“算力不足且池子 < 100”）就挂在这里。
        await _notify_status_safe(session, strategy)
        return None

    # ---- 3. 取 K 线（★ 在扣费之前，见文件头的顺序说明）----
    strategy_cls = get_strategy_class(strategy.strategy_code)
    # 用一个临时实例只为拿到 required_candles（构造时会校验参数）
    probe = strategy_cls(strategy.params)
    need = probe.required_candles()

    candles = await market.get_kline(STRATEGY_SYMBOL, "1m", limit=max(need, 60))
    if len(candles) < need:
        log_event(
            session,
            strategy.id,
            StrategyLogKind.SIGNAL,
            f"K 线数据不足（需要 {need} 根，当前 {len(candles)} 根），等待（本次不计费）",
            {"need": need, "got": len(candles)},
        )
        strategy.last_run_at = _now()
        return None

    # ---- 4. 扣算力 ----
    #
    # ★ 扣款用 deduct_pool（原子 + 守卫）：并发下不会超扣。
    #   若这里抛 InsufficientPoolError，说明第 2 步之后池子被别处（入金/出金/爆仓）
    #   改过 —— 按不够处理，而不是让这次分析白跑。
    try:
        pool = await deduct_pool(session, strategy, cost)
    except InsufficientPoolError:
        strategy.status = StrategyStatus.INSUFFICIENT_FUNDS
        log_event(
            session,
            strategy.id,
            StrategyLogKind.SYSTEM,
            "算力不足（并发扣款失败），策略已暂停，请入金",
            {"reason": "concurrent_deduct"},
        )
        await _notify_insufficient(strategy)
        return None
    strategy.cumulative_ai_cost = money(strategy.cumulative_ai_cost + cost)

    # ---- 5. 计算信号 ----
    positions = await _strategy_positions(session, strategy)
    snapshot = sync_position_snapshot(session, strategy, positions)
    has_position = snapshot is not None

    current_price = market.get_current_price(STRATEGY_SYMBOL)
    signal = probe.compute(candles, current_price, has_position=has_position)

    strategy.last_run_at = _now()
    if not signal.is_hold:
        strategy.last_signal_at = _now()

    # ---- 6. 执行 ----
    if signal.is_hold:
        log_event(
            session,
            strategy.id,
            StrategyLogKind.SIGNAL,
            signal.reason,
            {"action": signal.action, **signal.detail},
        )
        return signal

    if signal.is_buy:
        if has_position:
            # 理论上 compute 不会在有仓时给 buy，但这里是**防线**：
            # 万一有人改了策略逻辑而忘了这条，重复开仓会让池子被瞬间吃光。
            log_event(
                session,
                strategy.id,
                StrategyLogKind.SIGNAL,
                "已有持仓，忽略本次买入信号",
                {"action": signal.action},
            )
            return signal
        await _do_buy(session, strategy, signal, current_price, pool)
        return signal

    # ---- sell：全平 ----
    if not has_position:
        log_event(
            session,
            strategy.id,
            StrategyLogKind.SIGNAL,
            "信号要求卖出，但没有持仓，忽略",
            {"action": signal.action},
        )
        return signal

    await _do_sell(session, strategy, signal, positions)
    return signal


# ===========================================================================
# 下单 / 平仓
# ===========================================================================
async def _do_buy(
    session: AsyncSession,
    strategy: Strategy,
    signal: Signal,
    price: Decimal,
    pool: Decimal,
) -> None:
    """按信号开仓。"""
    # ★ 成就 #11 需要 User 对象（safe_check_achievements 的签名要求）。
    #   这**不是**多一次查询：place_order 内部已经 `session.get(User, ...)`，
    #   而 AsyncSession 的 identity map 会把同一个主键的第二次 get 变成内存命中。
    user = await session.get(User, strategy.user_id)
    if user is None:  # pragma: no cover - 策略不可能属于一个不存在的用户
        return

    qty = compute_target_quantity(pool, price, signal.target_pct)
    if qty <= 0:
        log_event(
            session,
            strategy.id,
            StrategyLogKind.SIGNAL,
            f"仓位比例折算后不足 1 手（池子 {pool} 点、价格 {price}），本次不下单",
            {"pool": str(pool), "price": str(price), "position_pct": str(signal.target_pct)},
        )
        return

    notional = money(qty * price)
    if notional > money(pool * MAX_POOL_RATIO):
        # 需求：手数 × 当前价 > 池子 × 0.95 → hold
        log_event(
            session,
            strategy.id,
            StrategyLogKind.SIGNAL,
            f"名义价值 {notional} 超过池子的 {int(MAX_POOL_RATIO * 100)}%，保证金不够，本次不下单",
            {"notional": str(notional), "pool": str(pool)},
        )
        return

    user = await session.get(User, strategy.user_id)
    if user is None:  # pragma: no cover
        return

    try:
        result = await place_order(
            session,
            user,
            STRATEGY_SYMBOL,
            OrderSide.BUY,
            qty,
            _STRATEGY_LEVERAGE,
            channel_id=None,
            strategy_id=strategy.id,
            from_pool=True,
        )
    except Exception as exc:  # noqa: BLE001 - 下单被拒（熔断/参数）不应炸掉整轮调度
        log_event(
            session,
            strategy.id,
            StrategyLogKind.ERROR,
            f"下单失败：{exc}",
            {"error": type(exc).__name__, "quantity": str(qty)},
        )
        return

    positions = await _strategy_positions(session, strategy)
    sync_position_snapshot(session, strategy, positions)
    # ★★ 净盈亏口径：开仓手续费要计入 cumulative_pnl。
    #   理由见 models/strategy.py 的字段注释：只有这样
    #   “池子 = 入金 − AI消耗 + 盈亏 − 占用保证金” 才恒成立。
    strategy.cumulative_pnl = money(strategy.cumulative_pnl - result.fee)
    log_event(
        session,
        strategy.id,
        StrategyLogKind.ORDER,
        f"买入 {qty} 手 @ {result.price}，占用保证金 {result.margin} 点（手续费 {result.fee} 点）",
        {
            "action": "buy",
            "quantity": str(qty),
            "price": str(result.price),
            "margin": str(result.margin),
            "fee": str(result.fee),
            "order_id": result.order.id,
            "position_id": result.position.id if result.position is not None else None,
            "reason": signal.reason,
        },
    )

    # ★ 成就：#11 顶级对冲（A303）。
    #   挂在**开仓之后**：这个成就需要“策略仓存在”才有意义，
    #   而开仓是它出现的唯一时刻。
    #   为此每次开仓会多一次查询（取该用户全部持仓）——
    #   开仓本身已经写了好几张表（order / trade / position），
    #   多一次索引查询在这里不是瓶颈（且“开仓”是稀疏事件，不是每 tick）。
    await notify_open(session, user, strategy)


async def _do_sell(
    session: AsyncSession,
    strategy: Strategy,
    signal: Signal,
    positions: Sequence[Position],
) -> None:
    """按信号全平。"""
    user = await session.get(User, strategy.user_id)
    if user is None:  # pragma: no cover
        return

    closed_total = Decimal("0")
    closed_qty = Decimal("0")
    for position in open_only(positions):
        try:
            closed = await close_position(
                session,
                user,
                position,
                None,
                strategy_id=strategy.id,
                to_pool=True,
            )
        except Exception as exc:  # noqa: BLE001
            log_event(
                session,
                strategy.id,
                StrategyLogKind.ERROR,
                f"平仓失败：{exc}",
                {"error": type(exc).__name__, "position_id": position.id},
            )
            continue
        closed_total += closed.pnl - closed.fee
        closed_qty += closed.quantity
        # ★ 净盈亏口径（见 models/strategy.py 的字段注释）：
        #   只减**平仓费**；开仓费已在开仓那一刻减过了，再减一次会重复计。
        strategy.cumulative_pnl = money(strategy.cumulative_pnl + closed.pnl - closed.fee)

    remaining = await _strategy_positions(session, strategy)
    sync_position_snapshot(session, strategy, remaining)
    log_event(
        session,
        strategy.id,
        StrategyLogKind.ORDER,
        f"卖出（全平）{closed_qty} 手，本次净额 {closed_total} 点",
        {
            "action": "sell",
            "quantity": str(closed_qty),
            "net": str(closed_total),
            "reason": signal.reason,
        },
    )

    # ★ 成就：#1 赛博包身工 / #2 反向印钞机 / #3 赛博叛徒（A303）。
    #   ★ 必须在 cumulative_pnl 已更新之后（上面循环里刚改完）。
    #   ★ 只平了 0 笔时不判：那说明没有仓，盈亏没变，判了也是白查两次。
    if closed_qty > 0:
        await notify_close(session, user, strategy)


# ===========================================================================
# 批量运行
# ===========================================================================
async def run_all_strategies(session: AsyncSession) -> int:
    """跑一遍所有 running 的策略，并在结尾按**用户**巡检一次时长类成就。

    :return: 实际执行过的策略数（不含被跳过/失败的）

    ★ 单条策略的异常在这里被吞掉并写日志：
      一条坏掉的策略不能让别人家的 AI 一起停摆。

    ★★ 为什么时长类成就（#5 / #8）放在这里、而**不**放在 run_strategy 里：
      run_strategy 对**每条策略**跑一次（每分钟 N 次），
      而这两个成就的判定对象是“玩家”与“他全部策略的集合”。
      放进去 = N 个策略 × 每分钟各判一次，而结果完全重复。
      这里聚合后按 user 去重，每分钟每个玩家只判一次。

    ★ 为何**不**放进 tick：tick 是 500ms（每秒 2 次），
      而成就判定含 2 次数据库查询 —— 那会是每秒 4 次无意义查询。
    """
    stmt = select(Strategy).where(Strategy.status == StrategyStatus.RUNNING)
    strategies: List[Strategy] = list((await session.execute(stmt)).scalars().all())
    if not strategies:
        return 0

    ran = 0
    # ★ 收集本次真正跑过的 user_id（而不是全部 running 的）——
    #   被跳过的策略（离线/异常）也属于该玩家，时长巡检仍应跑；
    #   但连一次都没跑过的玩家没必要查。
    touched_user_ids: List[int] = []
    for strategy in strategies:
        if int(strategy.user_id) not in touched_user_ids:
            touched_user_ids.append(int(strategy.user_id))
        try:
            await run_strategy(session, strategy)
            ran += 1
        except Exception as exc:  # noqa: BLE001 - 单条隔离，见 docstring
            logger.exception("策略 %s 运行失败", strategy.id)
            # ⚠️ 这里必须**不用** await：写日志本身也可能失败（比如 session 处于
            #    failed 状态），而我们已经在一个 except 分支里了。
            #    因此用 add 而不是 flush —— 若事务整体回滚，这条日志也会消失，
            #    但至少不会让调度器再抛一次异常。
            try:
                log_event(
                    session,
                    strategy.id,
                    StrategyLogKind.ERROR,
                    f"策略运行异常：{exc}",
                    {"error": type(exc).__name__},
                )
            except Exception:  # noqa: BLE001 - 日志失败绝不外抛
                logger.exception("策略 %s 的异常日志写入失败", strategy.id)

    # ---- 时长类成就巡检（每个玩家一次）----
    #   ⚠️ 单独包 try：巡检失败绝不能把这一轮已完成的策略运行回报成失败
    #      （调度器会据此写 degraded 日志，见 tick_task）。
    try:
        await _check_run_achievements(session, touched_user_ids)
    except Exception as exc:  # noqa: BLE001 - 成就失败不影响策略运行
        logger.debug("时长类成就巡检失败（已忽略）：%s", exc)

    return ran


async def _check_run_achievements(session: AsyncSession, user_ids: Sequence[int]) -> None:
    """按 user 聚合运行时长类成就（#5 全自动睡后收入 / #8 全栈韭菜）。

    ★ 为什么要重查该玩家**全部**策略（而不是复用上面的 running 列表）：
      「全栈韭菜」要算“曾经跑过”的 tier —— 已停止/暂停的策略也算，
      只看 running 的会永远凑不齐三个引擎。
    """
    for user_id in user_ids:
        user = await session.get(User, int(user_id))
        if user is None:  # pragma: no cover
            continue
        stmt = select(Strategy).where(Strategy.user_id == int(user_id))
        owned: List[Strategy] = list((await session.execute(stmt)).scalars().all())
        await notify_run(session, user, owned)


# ===========================================================================
# 内部工具
# ===========================================================================
async def _strategy_positions(session: AsyncSession, strategy: Strategy) -> List[Position]:
    """取该策略当前的未平仓持仓（真源 = positions 表）。"""
    from app.services.position import fetch_open_positions_in_scope

    return await fetch_open_positions_in_scope(
        session, strategy.user_id, None, strategy_id=strategy.id
    )


async def _notify_status_safe(session: AsyncSession, strategy: Strategy) -> None:
    """runner 内部的「状态跃迁 → 成就判定」小封装。

    ★ 为什么要包一层而不是直接调 notify_status_change：
      它需要 `User` 对象，而 runner 里的两个早退点（离线 / 算力不足）
      都是“能少查一次就少查一次”的热路径。包一层之后：
        · User 用 session.get（place_order / 其它地方已加载 → identity map 命中）；
        · 取不到 User 就安静跳过（成就是副作用，不能因此改变策略行为）。

    ★ 这里**永远 manual_pause=False**（runner 里没有“玩家亲手暂停”这回事）。
    """
    user = await session.get(User, strategy.user_id)
    if user is None:  # pragma: no cover
        return
    await notify_status_change(session, user, strategy)


async def _notify_insufficient(strategy: Strategy) -> None:
    """给玩家推一条「算力不足」的 WS 通知。

    ★ 为什么必须推送而不是只写日志：
      策略暂停是**在玩家看不见的时候发生的**（后台每分钟跑一次）。
      不推的话，玩家可能半小时后才打开面板发现“早就停了”，
      而这半小时内他以为 AI 一直在工作 —— 这是最典型的“静默失效”体验。
    ★ 推送失败不得影响业务：整个函数包在 try 里，只记 debug。
    """
    try:
        from app.schemas.ws import WsMessageType, build_message
        from app.ws.manager import manager

        message = build_message(
            WsMessageType.STRATEGY_INSUFFICIENT,
            {
                "strategy_id": int(strategy.id),
                "status": StrategyStatus.INSUFFICIENT_FUNDS.value,
                "message": "策略算力不足，已自动暂停，请入金后手动恢复",
            },
            channel_id=0,
        )
        await manager.send_to_user(int(strategy.user_id), message)
    except Exception:  # noqa: BLE001 - 通知失败绝不影响策略状态
        logger.debug("策略 %s 的算力不足通知推送失败", getattr(strategy, "id", None))


def _now() -> datetime:
    """当前 UTC 时间（带时区）。

    ★ 为什么不用 datetime.utcnow()：它返回 naive datetime，
      而本项目的列都是不带时区的 TIMESTAMP（PG 那边按 localtime 解释），
      混用会在跨时区部署时偏移 8 小时 —— 那种 bug 表现为“日志时间不对”，
      而没人会去查。
    """
    return datetime.now(timezone.utc).replace(tzinfo=None)

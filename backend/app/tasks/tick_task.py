# 文件路径: backend/app/tasks/tick_task.py
# 用途: 主循环任务 —— 每 TICK_INTERVAL_MS（默认 500ms）推进一次行情，并完成
#       行情发布、限价单撮合、爆仓巡检、tick 采样落库、广播（占位）。
#
# 设计说明
# ------------------------------------------------------------------
# 【容错原则（用户要求：不能让单个 tick 崩溃整个调度器）】
#   本文件把一次 tick 拆成 6 个**互相独立**的步骤，每步单独 try/except：
#     1) 引擎生成行情      失败 → 直接结束本次 tick（后续步骤无数据可用）
#     2) 写 Redis + K 线   失败 → 记错误，继续（内存镜像仍已更新）
#     3) 广播（占位）      失败 → 记错误，继续
#     4) tick 采样落库     失败 → 记错误，继续
#     5) 限价单撮合        失败 → 记错误，继续
#     6) 爆仓巡检          失败 → 记错误，继续
#   任何一步出错都只影响本步，绝不中断 500ms 的节奏，也不会让调度器停摆。
#   所有错误汇总在返回的 TickStats.errors 里，便于监控与排查。
#
# 【引擎是进程级单例】
#   Mode A 引擎持有全部品种的当前价格与 tick 计数，必须是单例；
#   若每次 tick 新建一个，价格会不断被重置为初始值。
#   （Mode B / C 是「每频道一个引擎」，属于频道模块，不在这里。）
#
# 【tick 采样落库】
#   每 500ms × 11 品种 ≈ 22 行/秒，直接全量入库会让 ticks 表迅速膨胀。
#   因此按 TICK_DB_SAMPLE_EVERY 采样（默认每 10 个 tick 存 1 组，约 2.2 行/秒），
#   既有足够的历史供复盘与重建 K 线，又不至于把数据库写爆。
#   Redis 里的 K 线是**全量**的，两者用途不同：
#     · Redis K 线 → 前端图表（近实时、全量、滚动淘汰）
#     · ticks 表   → 长期回放与统计（采样、持久）
#
# 【广播占位】
#   第 3 步目前只打日志。等 ws/manager.py 完成后，把 _log_broadcast() 换成
#   manager.broadcast_market(prices, ts) 即可，其余代码无需改动。

from __future__ import annotations

import logging
from collections import defaultdict
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Dict, List, Mapping, Optional

from sqlalchemy import select

from app.core.database import session_scope
from app.models.base import ChannelMode, OrderSide, OrderStatus, OrderType, PositionStatus
from app.models.order import Order
from app.models.position import Position
from app.models.tick import Tick
from app.models.user import User
from app.services import market
from app.services.engine import ModeAEngine, now_ms
from app.services.liquidation import check_liquidation
from app.services.position import now_utc
from app.services.trade import fill_limit_order

logger = logging.getLogger(__name__)

__all__ = [
    "TICK_DB_SAMPLE_EVERY",
    "LOG_TICK_BROADCAST",
    "TickStats",
    "get_mode_a_engine",
    "reset_mode_a_engine",
    "run_tick",
]

# 每多少个 tick 往 ticks 表写一组采样（默认 10 → 约 2.2 行/秒）
TICK_DB_SAMPLE_EVERY: int = 10

# 是否打印每 tick 的广播占位日志。开启后每秒 2 行；
# 接入真正的 WebSocket 广播后建议置 False（或把级别降到 DEBUG）。
LOG_TICK_BROADCAST: bool = True


# ===========================================================================
# 引擎单例
# ===========================================================================
_engine: Optional[ModeAEngine] = None
_tick_counter: int = 0


def get_mode_a_engine() -> ModeAEngine:
    """获取（惰性创建）全局 Mode A 引擎单例。"""
    global _engine
    if _engine is None:
        _engine = ModeAEngine()
        logger.info("Mode A 价格引擎已初始化，品种数 %d", len(_engine.snapshot()))
    return _engine


def reset_mode_a_engine(seed: Optional[int] = None) -> ModeAEngine:
    """重建 Mode A 引擎（测试用；线上重置行情也可用）。

    :param seed: 随机种子；None 表示用系统熵（真随机）
    """
    global _engine, _tick_counter
    _engine = ModeAEngine(seed=seed)
    _tick_counter = 0
    market.clear_price_cache()
    logger.info("Mode A 价格引擎已重置（seed=%s）", seed)
    return _engine


# ===========================================================================
# 结果对象
# ===========================================================================
@dataclass
class TickStats:
    """一次 tick 的执行统计。"""

    tick_index: int = 0                                  # 引擎已推进的 tick 数
    ts: int = 0                                          # 本 tick 的 epoch 毫秒
    prices_written: int = 0                              # 成功写入的品种数
    tick_rows_saved: int = 0                             # 本次落库的 ticks 行数（采样命中时 > 0）
    orders_filled: int = 0                               # 成交的限价单数
    orders_cancelled: int = 0                            # 因余额不足被撤的限价单数（P4）
    orders_expired: int = 0                              # 过期失效的限价单数
    liquidated_users: List[int] = field(default_factory=list)  # 本 tick 被强平的用户
    errors: List[str] = field(default_factory=list)      # 出错的步骤名，便于监控告警

    @property
    def ok(self) -> bool:
        """本次 tick 是否一切正常。"""
        return not self.errors

    def as_dict(self) -> Dict[str, Any]:
        return {
            "tick_index": self.tick_index,
            "ts": self.ts,
            "prices_written": self.prices_written,
            "tick_rows_saved": self.tick_rows_saved,
            "orders_filled": self.orders_filled,
            "orders_cancelled": self.orders_cancelled,
            "orders_expired": self.orders_expired,
            "liquidated_users": list(self.liquidated_users),
            "ok": self.ok,
            "errors": list(self.errors),
        }


# ===========================================================================
# 主循环
# ===========================================================================
async def run_tick() -> TickStats:
    """执行一次 tick（由调度器每 500ms 调用一次）。

    本函数**永不抛异常**：任何异常都会被捕获、记录、汇总到 TickStats.errors，
    保证调度器不会因为单次失败而中断。
    """
    global _tick_counter

    engine = get_mode_a_engine()
    ts = now_ms()
    _tick_counter += 1

    stats = TickStats(tick_index=engine.tick_index + 1, ts=ts)

    # ---- 步骤 1：引擎生成新行情（失败则本次 tick 无意义，直接结束）----
    try:
        prices: Dict[str, Decimal] = engine.tick()
    except Exception as exc:  # noqa: BLE001
        logger.exception("价格引擎推进失败: %s", exc)
        stats.errors.append("engine")
        return stats

    # ---- 步骤 2：写 Redis（最新价 + tick 快照）并追加 K 线 ----
    applied: Dict[str, Decimal] = {}
    try:
        applied = await market.publish_tick(prices, ts=ts, event_tag=engine.last_event_tag)
        stats.prices_written = len(applied)
    except Exception as exc:  # noqa: BLE001
        logger.exception("行情发布失败: %s", exc)
        stats.errors.append("market")

    # ---- 步骤 3：广播（占位，等 ws/manager.py 接入）----
    try:
        _log_broadcast(engine, applied, ts)
    except Exception as exc:  # noqa: BLE001
        logger.exception("广播占位失败: %s", exc)
        stats.errors.append("broadcast")

    # ---- 步骤 4：tick 采样落库（每 TICK_DB_SAMPLE_EVERY 个 tick 存一次）----
    if _tick_counter % TICK_DB_SAMPLE_EVERY == 0:
        try:
            stats.tick_rows_saved = await _persist_tick_sample(prices, ts, engine.last_event_tag)
        except Exception as exc:  # noqa: BLE001
            logger.exception("tick 采样落库失败: %s", exc)
            stats.errors.append("persist_tick")

    # ---- 步骤 5：限价单撮合 ----
    try:
        filled, cancelled, expired = await match_limit_orders()
        stats.orders_filled = filled
        stats.orders_cancelled = cancelled
        stats.orders_expired = expired
    except Exception as exc:  # noqa: BLE001
        logger.exception("限价单撮合失败: %s", exc)
        stats.errors.append("match_orders")

    # ---- 步骤 6：爆仓巡检（按用户聚合，保证金率 ≤ 0.5% 即强平）----
    try:
        stats.liquidated_users = await scan_liquidations()
    except Exception as exc:  # noqa: BLE001
        logger.exception("爆仓巡检失败: %s", exc)
        stats.errors.append("liquidation")

    return stats


def _log_broadcast(engine: ModeAEngine, prices: Mapping[str, Decimal], ts: int) -> None:
    """广播占位实现：只打日志。

    接入 ws/manager.py 后替换为：
        await manager.broadcast_market(prices, ts=ts, event_tag=engine.last_event_tag)
    """
    if not LOG_TICK_BROADCAST or not prices:
        return
    preview = ", ".join(f"{symbol}={price}" for symbol, price in list(prices.items())[:4])
    logger.info(
        "[广播占位] tick #%d ts=%d 共 %d 个品种 | %s ...",
        engine.tick_index,
        ts,
        len(prices),
        preview,
    )


# ===========================================================================
# 步骤 4：tick 采样落库
# ===========================================================================
async def _persist_tick_sample(
    prices: Mapping[str, Decimal],
    ts: int,
    event_tag: Optional[str],
) -> int:
    """把本 tick 的 11 个品种价格各写一行 ticks（采样）。

    :param event_tag: 若本 tick 受事件影响，记录事件类型（如 "quiz"）
    :return: 写入的行数
    """
    rows = [
        Tick(
            symbol=symbol,
            price=price,
            ts=int(ts),
            mode=ChannelMode.A,
            channel_id=None,  # Mode A 不属于任何频道
            event_tag=event_tag,
        )
        for symbol, price in prices.items()
    ]
    if not rows:
        return 0

    async with session_scope() as session:
        session.add_all(rows)
    return len(rows)


# ===========================================================================
# 步骤 5：限价单撮合
# ===========================================================================
async def match_limit_orders() -> tuple[int, int, int]:
    """撮合所有挂单中的限价单（设计文档 6.5 / 决策 P4）。

    对每笔 pending 限价单依次判断：
      1) **已过期**（超过 3 分钟）→ 置 expired
      2) 未达价（买：现价 > 委托价；卖：现价 < 委托价）→ 保持 pending，等下一 tick
      3) 达价 → 调 trade.fill_limit_order()：
           · 余额足够 → 成交（建仓 + 扣款 + 置 filled）
           · 余额不足 → 置 cancelled（P4 规则：不成交、不扣款）

    :return: (成交数, 因余额不足撤单数, 过期数)
    """
    async with session_scope() as session:
        stmt = select(Order).where(
            Order.status == OrderStatus.PENDING,
            Order.type == OrderType.LIMIT,
        )
        orders: List[Order] = list((await session.execute(stmt)).scalars().all())
        if not orders:
            return 0, 0, 0

        now = now_utc()
        filled = cancelled = expired = 0

        for order in orders:
            # ---- 1) 过期优先：到期即作废，不再尝试成交 ----
            if order.expires_at is not None and order.expires_at <= now:
                order.status = OrderStatus.EXPIRED
                expired += 1
                logger.info("限价单过期失效: order_id=%s %s", order.id, order.symbol)
                continue

            # ---- 价格有效性 ----
            if order.price is None:
                order.status = OrderStatus.CANCELLED
                order.cancelled_at = now
                cancelled += 1
                continue

            # ---- 2) 是否达价 ----
            try:
                current = market.get_current_price(order.symbol)
            except Exception as exc:  # noqa: BLE001 - 行情取不到就等下一 tick
                logger.warning("读取 %s 行情失败，跳过该限价单: %s", order.symbol, exc)
                continue

            limit_price = order.price
            reached = (
                current <= limit_price
                if order.side == OrderSide.BUY
                else current >= limit_price
            )
            if not reached:
                continue

            # ---- 3) 达价 → 尝试成交 ----
            user = await session.get(User, order.user_id)
            if user is None:
                # 用户已不存在：撤单而不是留下悬空订单
                order.status = OrderStatus.CANCELLED
                order.cancelled_at = now
                cancelled += 1
                continue

            result = await fill_limit_order(session, user, order)
            if result is None:
                # P4：余额不足 → 已在 fill_limit_order 内置为 cancelled
                cancelled += 1
                logger.info(
                    "限价单因余额不足被撤: order_id=%s user_id=%s 需要 %s 余额 %s",
                    order.id,
                    order.user_id,
                    limit_price * order.quantity,
                    user.balance,
                )
            else:
                filled += 1
                logger.info(
                    "限价单成交: order_id=%s user_id=%s %s %s @ %s",
                    order.id,
                    order.user_id,
                    order.symbol,
                    order.side,
                    result.price,
                )

        return filled, cancelled, expired


# ===========================================================================
# 步骤 6：爆仓巡检
# ===========================================================================
async def scan_liquidations() -> List[int]:
    """巡检全部未平仓持仓，保证金率 ≤ 0.5% 的用户立即强平。

    实现要点：
      · **一次**查出所有未平仓持仓，再按 user_id 聚合 —— 避免每个用户一次查询
      · 强平判定复用 liquidation.check_liquidation()（未触发时返回 None）
      · 单个用户强平失败不影响其他用户（内部 try/except）

    :return: 本 tick 被强平的用户 ID 列表
    """
    async with session_scope() as session:
        stmt = select(Position).where(Position.status == PositionStatus.OPEN)
        positions: List[Position] = list((await session.execute(stmt)).scalars().all())
        if not positions:
            return []

        grouped: Dict[int, List[Position]] = defaultdict(list)
        for position in positions:
            grouped[position.user_id].append(position)

        liquidated: List[int] = []

        for user_id, user_positions in grouped.items():
            user = await session.get(User, user_id)
            if user is None:
                continue
            try:
                result = await check_liquidation(session, user, user_positions)
            except Exception as exc:  # noqa: BLE001 - 单个用户失败不影响别人
                logger.error("用户 %s 强平失败: %s", user_id, exc)
                continue

            if result is None:
                continue

            liquidated.append(user_id)
            action = result.action.code if result.action is not None else "unknown"
            logger.warning(
                "用户 %s 爆仓强平：平仓 %d 笔，余额 %s，去向 %s（%s）",
                user_id,
                len(result.closed),
                result.balance_after,
                action,
                result.action.label if result.action is not None else "-",
            )

        return liquidated

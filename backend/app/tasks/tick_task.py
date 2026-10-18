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
# 【DB 降级：步骤 4/5/6 都必须能在 DB 不可用时“秒退”（真实故障修复）】
#   现象：无 PostgreSQL 启动时，步骤 5（撮合）查库会阻塞很久（实测丢包场景 21s），
#   tick 一直不结束 → APScheduler 的 max_instances=1 生效 → 后续 tick 全部被 skip，
#   日志被 maximum number of running instances reached 刷屏。
#   修复：步骤 4/5/6 全部经 core/db_guard.run_db_task 执行，得到三层保护：
#     · 硬超时 2s（asyncio.wait_for）        —— 保证单步耗时上限
#     · 熔断 30s（首次失败后的零开销跳过）   —— 保证后续 tick 不再被拖
#     · 日志只在状态变化时打（不刷屏）
#   另：core/database.py 给引擎加了 connect_args timeout，让 asyncpg 自己快速失败。
#   结果：DB 挂了，行情依旧 500ms 一跳（价格写 Redis/K 线照常），
#   只是「撮合/巡检/采样」暂停，恢复后自动继续。
#   被跳过的步骤记在 TickStats.db_skipped（不是 errors —— 降级不是故障）。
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
from typing import Any, Dict, List, Mapping, Optional, Tuple

from sqlalchemy import select

from app.core.database import session_scope
from app.core.db_guard import db_available_now, run_db_task
from app.core.redis_guard import redis_available_now
from app.models.base import ChannelMode, OrderSide, OrderStatus, OrderType, PositionStatus
from app.models.order import Order
from app.models.position import Position
from app.models.tick import Tick
from app.models.user import User
from app.services import broadcast, market, market_circuit
from app.services import circuit_notify
from app.services.engine import ModeAEngine, now_ms
from app.services.liquidation import check_liquidation
from app.services.position import money, now_utc
from app.services.trade import fill_limit_order
# ★ 钱包抽象层：撮合日志/撤单判断都要看**本单所属域**的余额
from app.services.wallet import get_balance

logger = logging.getLogger(__name__)

__all__ = [
    "TICK_DB_SAMPLE_EVERY",
    "LOG_TICK_BROADCAST",
    "TickStats",
    "LiquidationNotice",
    "get_mode_a_engine",
    "reset_mode_a_engine",
    "run_tick",
    "match_limit_orders",
    "scan_liquidations",
    "_notify_liquidation",
]

# 每多少个 tick 往 ticks 表写一组采样（默认 10 → 约 2.2 行/秒）
TICK_DB_SAMPLE_EVERY: int = 10

# 是否把每帧广播也打一条日志。
# 现在已有**真正的 WebSocket 广播**（并会把送达连接数计入 TickStats），
# 因此默认关闭 —— 否则每秒两行「tick 已广播」会把真正有用的日志淹掉。
# 需要排查广播问题时把它设为 True（或看 /health 的 websocket 统计）。
LOG_TICK_BROADCAST: bool = False


# ===========================================================================
# 引擎单例
# ===========================================================================
_engine: Optional[ModeAEngine] = None
_tick_counter: int = 0


def get_mode_a_engine() -> ModeAEngine:
    """获取（惰性创建）全局 Mode A 引擎单例。

    ★ 创建后立刻把引擎的**分数**投影到 market 镜像：
      `/api/symbols` 与 WS 首次快照可能在第一个 tick 之前就被调用（
      启动后 500ms 内），那时镜像还是空的 —— 有这一步才能保证
      “接口给的分数”与“引擎里的分数”从第一帧就是同一个值。
      （不写 Redis：重启恢复由 main.py 的 refresh_quantities_from_redis 负责）
    """
    global _engine
    if _engine is None:
        _engine = ModeAEngine()
        market.set_quantities_local(_engine.snapshot_averages(), _engine.snapshot_class_totals())
        logger.info("Mode A 价格引擎已初始化，品种数 %d", len(_engine.snapshot()))
    return _engine


def reset_mode_a_engine(seed: Optional[int] = None) -> ModeAEngine:
    """重建 Mode A 引擎（测试用；线上重置行情也可用）。

    :param seed: 随机种子；None 表示用系统熵（真随机）
    """
    global _engine, _tick_counter
    _engine = ModeAEngine(seed=seed)
    _tick_counter = 0
    # clear_price_cache 内部已一并清掉分数镜像（见 services/market），
    # 因此这里必须重新投影一次，否则重置后镜像会空着（接口回退到初始值，
    # 一致但会丢掉“引擎已经重置过”这个事实）。
    market.clear_price_cache()
    market.set_quantities_local(_engine.snapshot_averages(), _engine.snapshot_class_totals())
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
    # 因 DB 不可用/被关掉而**主动跳过**的步骤名。
    # 单独一列而不是塞进 errors：降级不是故障 —— tick 循环仍然健康，
    # 只是暂时不做 DB 相关工作；监控应区别对待这两类信号。
    db_skipped: List[str] = field(default_factory=list)
    # 本 tick 是否因 Redis 不可用而跳过了行情落 Redis（内存镜像仍然已更新）
    redis_degraded: bool = False
    # 本 tick 行情被推送给多少个 WebSocket 连接（0 = 无人在线，属正常）
    clients_notified: int = 0
    # ★ 本 tick **新**触发熔断的品种（已熔断的不重复计）
    circuit_triggered: List[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        """本次 tick 是否一切正常（被跳过不算错误，见 db_skipped 说明）。"""
        return not self.errors

    @property
    def degraded(self) -> bool:
        """本次 tick 是否处于降级运行（跳过了 DB 步骤，或 Redis 未能写入）。"""
        return bool(self.db_skipped) or self.redis_degraded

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
            "degraded": self.degraded,
            "redis_degraded": self.redis_degraded,
            "clients_notified": self.clients_notified,
            "circuit_triggered": list(self.circuit_triggered),
            "db_skipped": list(self.db_skipped),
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
        # 内存镜像总是会更新（market 内部先写镜像再写 Redis），
        # 因此这里只标记「Redis 侧是否降级」，价格本身仍然有效。
        stats.redis_degraded = not redis_available_now()
    except Exception as exc:  # noqa: BLE001
        logger.exception("行情发布失败: %s", exc)
        stats.errors.append("market")

    # ---- 步骤 2.5：同步**分数**（均分 / 总分）----
    # ★★ 分数系统改造新增。两个作用：
    #   ① 把引擎里的分数投影到 market 的内存镜像（接口/广播读它）；
    #   ② 分数变化时落 Redis（重启后不丢）。
    #   ⚠️ 用 try 包住且**不影响主流程**：分数同步失败绝不能让行情停摆（
    #      价格才是交易赖以进行的量）。
    try:
        await market.sync_quantities(
            engine.snapshot_averages(), engine.snapshot_class_totals()
        )
    except Exception as exc:  # noqa: BLE001
        logger.exception("分数同步失败（行情不受影响）: %s", exc)
        stats.errors.append("quantities")

    # ---- 步骤 2.7：行情熔断（观察 + 触发）----
    # ★★ 为什么每 tick 都要观察（而不是只在事件/插针时看）：
    #   熔断口径是**滚动 5 分钟窗口**（Q1），而价格每 500ms 变一次 ——
    #   只看事件的话，“慢慢磨” 15 分钟凑出 15% 跌幅这种情形永远触发不了。
    #
    # ★ 顺序提醒：必须在 engine.tick() 之后（拿到本帧价格）、在广播之前
    #   （这样本帧的 tick 载荷就能带上 locked，前端不用多等一帧）。
    #
    # ★ 容错：用 try 包住且不影响主流程 —— 熔断出问题绝不能让行情停摆。
    try:
        # 惰性恢复（每进程每作用域只试一次）：重启后窗口与锁不丢。
        # ⚠️ 放在 observe 之前：否则首个 tick 会把“从空窗口开始”这个错误状态
        #    当成既成事实（而恢复本可以给它 5 分钟的完整窗口）。
        await market_circuit.load_scopes_from_redis([market_circuit.GLOBAL_SCOPE])
        triggered = market_circuit.observe(market_circuit.GLOBAL_SCOPE, prices, now=ts)
        stats.circuit_triggered = [event.symbol for event in triggered]
        if triggered:
            # 广播 + 新闻 + 落库（内部逐项隔离，单个品种失败不影响其它）
            await circuit_notify.publish_triggers(
                triggered, lock_s=market_circuit.current_params().lock_s
            )
        # 尽力而为地落 Redis（带限频与降采样，不可用时静默跳过）
        await market_circuit.persist_scopes([market_circuit.GLOBAL_SCOPE], now=ts)
    except Exception as exc:  # noqa: BLE001
        logger.exception("行情熔断检查失败（行情不受影响）: %s", exc)
        stats.errors.append("circuit_breaker")

    # ---- 步骤 3：广播（推送给所有 WebSocket 连接）----
    # 经 services.broadcast：内部已吞掉所有异常（广播失败不能影响行情推进）。
    try:
        stats.clients_notified = await broadcast.broadcast_market(
            applied,
            ts=ts,
            event_tag=engine.last_event_tag,
            # ★ 带上当前分数：前端靠它更新「均分」那一列。
            #   为什么每帧都带（而不是只在考试时带）：
            #     前端可能中途刷新/重连，若只在变化时带，它就永远不知道当前分数；
            #     而且一个 11 键的小字典在 JSON 里的开销可以忽略（相比 prices）。
            averages=engine.snapshot_quantities_as_float(),
            # ★ 熔断中的品种与剩余秒数（状态通道，见 broadcast_market 的 locked 说明）
            locked=market_circuit.locked_map(market_circuit.GLOBAL_SCOPE, now=ts),
        )
        if LOG_TICK_BROADCAST:
            logger.info(
                "[广播] tick #%d 已推送 %d 个连接（%d 个品种）",
                engine.tick_index,
                stats.clients_notified,
                len(applied),
            )
    except Exception as exc:  # noqa: BLE001 - 双保险（broadcast 自身已容错）
        logger.exception("行情广播失败: %s", exc)
        stats.errors.append("broadcast")

    # ---- 步骤 4：tick 采样落库（每 TICK_DB_SAMPLE_EVERY 个 tick 存一次）----
    if _tick_counter % TICK_DB_SAMPLE_EVERY == 0:
        try:
            saved = await _persist_tick_sample(prices, ts, engine.last_event_tag)
            stats.tick_rows_saved = saved
            if saved == 0:
                # 0 行有两种可能：被熔断跳过、或 DB 被主动关掉（ENABLE_DB_TASKS=false）。
                # 单独记到 db_skipped：降级不是故障，不该污染 errors。
                stats.db_skipped.append("persist_tick")
        except Exception as exc:  # noqa: BLE001
            logger.exception("tick 采样落库失败: %s", exc)
            stats.errors.append("persist_tick")

    # ---- 步骤 5：限价单撮合 ----
    # run_db_task 保证：DB 不可用时 2s 内返回 (0,0,0) 并进入熔断，
    # 绝不把 tick 卡住（见 core/db_guard.py 里的故障复盘与实测数据）。
    try:
        filled, cancelled, expired = await match_limit_orders()
        stats.orders_filled = filled
        stats.orders_cancelled = cancelled
        stats.orders_expired = expired
        if (filled, cancelled, expired) == (0, 0, 0) and not db_available_now():
            stats.db_skipped.append("match_orders")
    except Exception as exc:  # noqa: BLE001
        logger.exception("限价单撮合失败: %s", exc)
        stats.errors.append("match_orders")

    # ---- 步骤 6：爆仓巡检（按用户聚合；逐笔比该笔自己的门槛，见 position.positions_at_risk）----
    try:
        liquidated = await scan_liquidations()
        stats.liquidated_users = liquidated
        if not liquidated and not db_available_now():
            stats.db_skipped.append("liquidation")
        # 强平通知只发给**当事玩家**（别人的爆仓不该出现在你的屏幕上）
        #
        # ★★ 单笔隔离（本轮审计新增）：以前这里没有 per-item 的 try/except ——
        #   若给玩家 A 发通知时抛异常，循环会**直接中断**，
        #   于是玩家 B / C **永远不知道自己被强平了** ——
        #   他们只会看到持仓突然消失，而没有任何解释（最难排查的那类事故）。
        #   现在每笔独立，一笔失败不影响其他人（与巡检内部“单个用户失败不影响别人”同原则）。
        for notice in liquidated:
            try:
                await _notify_liquidation(notice)
            except Exception as exc:  # noqa: BLE001 - 单笔通知失败不影响其他玩家
                logger.error(
                    "强平通知发送失败（已跳过该玩家）user=%s: %s", notice.user_id, exc
                )
    except Exception as exc:  # noqa: BLE001
        logger.exception("爆仓巡检失败: %s", exc)
        stats.errors.append("liquidation")

    return stats


def _log_broadcast(engine: ModeAEngine, prices: Mapping[str, Decimal], ts: int) -> None:
    """【已废弃】旧的广播占位实现。

    真正的广播已在 run_tick 步骤 3 中经 services.broadcast.broadcast_market() 完成。
    保留本函数仅为兼容可能的旧引用（含历史文档/测试），新代码不要调用它。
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


async def _notify_liquidation(notice: "LiquidationNotice") -> None:
    """给被强平玩家推一条 liquidation 通知（带去向按钮文案与强平明细）。

    载荷按设计文档 15.3：{user_id, total_loss, reason}；
    另外附上 detail，前端强平弹窗需要它：
      · action_code / action_label —— 去向（buji / stay / rooftop）与按钮文案
      · closed                      —— 被强平的持仓（**含强平价**，弹窗要显示）
      · closed_count / is_insolvent / balance_after / frozen / message
      · pnl / fee / open_fee        —— 拆分项（A140，见下）

    ★ `total_loss` 的口径（A140）：**账户真实变化额**，即
        −(平仓盈亏 − 平仓手续费 − 开仓手续费)
      两份手续费都要减：开仓费在开仓时就已扣掉，但它同样是“这一把亏掉的钱”。
      以前只减平仓费，弹窗会比账户实际减少额少一个开仓费。

    ⚠️ 这里曾经有两个问题（本步一并修掉，否则「上天台」界面永远出不来）：
      1) `_scan_liquidations_job` 明明算出了 result.action，却只把 user_id 传出来，
         action 被丢掉了 —— 于是自动强平（**最常见的那条路径**）
         从来不告诉前端玩家去了哪里，前端根本无法判断要不要显示上天台；
      2) `total_loss` 传的是 `info["balance"]`，也就是**强平后的余额**，
         而不是亏损额（字段名与语义不符，负余额被当成「亏损」）。
         现在改为传 result.total_pnl（平仓的已实现盈亏，亏损时为负）。

    金额从数据库现算（巡检刚结束，此刻余额就是爆仓后的真实值）。
    """

    async def _job() -> Dict[str, Any]:
        async with session_scope() as session:
            user = await session.get(User, notice.user_id)
            if user is None:
                return {}
            return {"frozen": user.frozen}

    info = await run_db_task(_job, label="tick.liquidation_notify", fallback=None, allow_probe=False)
    if not info:
        return

    await broadcast.broadcast_liquidation(
        notice.user_id,
        # ★ 净额（含**开仓 + 平仓**两份手续费）= 平仓盈亏 − 平仓费 − 开仓费。
        #   为什么必须减两次手续费（A140）：
        #     账号变化的完整链条是——
        #       开仓时：balance −= margin + 开仓费
        #       平仓时：balance += pnl − 平仓费 + 释放保证金
        #     全平时释放保证金 = margin，两式相加 → **balance 净变化 = pnl − 两份费**。
        #   以前只减了平仓费，于是弹窗说“亏 5,585”，而账户实际少了 6,525，
        #   玩家会怀疑系统算错账（差的那 940 正是开仓费）。
        total_loss=money(notice.total_pnl - notice.total_fee - notice.total_open_fee),
        reason="liquidation_insufficient",
        # ★ 钱包域写进信封（频道资金独立）：前端据此把弹窗显示在对应的页面
        channel_id=notice.channel_id,
        detail={
            # ★ 载荷里也带一份（前端可能只读 payload 不读信封）
            "channel_id": notice.channel_id,
            "balance_after": float(notice.balance_after),
            "frozen": info.get("frozen", False),
            "message": "保证金率已跌破该持仓的维持保证金线，已被强制平仓",
            # ★ 文案为何不再写“0.5%”：门槛自 A145 起按杠杆分档
            #   （1~10 倍 0.10% / 11~100 倍 0.25% / 101~1000 倍 0.50%），
            #   且按**开仓时**锁定。硬写一个数字必然会对一半玩家说谎。
            # ---- 盈亏拆分（弹窗展开“本次亏损”的构成用）----
            # 四个都给出：前端可以只显示净额，也可以展开看逐项拆分。
            # ⚠️ 不要把拆分值各自四舍五入后再相减当作净额 ——
            #    那与 total_loss 可能差 0.01。**净额一律以 total_loss 为准**。
            "pnl": float(notice.total_pnl),
            "fee": float(notice.total_fee),
            "open_fee": float(notice.total_open_fee),
            "net_pnl": float(
                money(notice.total_pnl - notice.total_fee - notice.total_open_fee)
            ),
            # ---- 去向（前端据此决定弹窗按钮文案 / 是否显示上天台）----
            "action_code": notice.action_code,
            "action_label": notice.action_label,
            "is_insolvent": notice.is_insolvent,
            # ---- 强平明细（弹窗显示「强平价格」）----
            "closed_count": notice.closed_count,
            "closed": notice.closed,
        },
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

    # 实际的 DB 写入放进 _job，交给 run_db_task 统一做超时/熔断保护。
    # 返回 0 表示「本次未写入」（被熔断跳过、或 DB 被关掉），调用方据此记为降级。
    async def _job() -> int:
        async with session_scope() as session:
            session.add_all(rows)
        return len(rows)

    saved = await run_db_task(
        _job, label="tick.persist_sample", fallback=0, allow_probe=False
    )
    return int(saved or 0)


# ===========================================================================
# 步骤 5：限价单撮合
# ===========================================================================
async def match_limit_orders() -> tuple[int, int, int]:
    """撮合所有挂单中的限价单（带快速失败保护）。

    :return: (成交数, 因余额不足撤单数, 过期数)

    本函数是**薄外层**：只负责把实际执行体交给 db_guard 保护，
    因此 DB 不可用时能在 2s 内返回 (0, 0, 0) 并进入熔断，不会把 tick 卡住。
    具体撮合规则见下面的 _match_limit_orders_job。
    """
    result = await run_db_task(
        _match_limit_orders_job,
        label="tick.match_orders",
        fallback=(0, 0, 0),
        allow_probe=False,
    )
    return (0, 0, 0) if result is None else result


async def _match_limit_orders_job() -> tuple[int, int, int]:
    """撮合的实际执行体（设计文档 6.5 / 决策 P4）。

    对每笔 pending 限价单依次判断：
      1) **已过期**（超过 3 分钟）→ 置 expired
      2) 未达价（买：现价 > 委托价；卖：现价 < 委托价）→ 保持 pending，等下一 tick
      3) 达价 → 调 trade.fill_limit_order()：
           · 余额足够 → 成交（建仓 + 扣款 + 置 filled）
           · 余额不足 → 置 cancelled（P4 规则：不成交、不扣款）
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

            # ---- 2.5 行情熔断（2026-10-13）：不成交、**不撤单**，继续保持 pending ----
            #
            # ★★ 为什么在这里拦（而不是在 services/trade.fill_limit_order 里）：
            #   本函数的职责就是「**该不该成交**」的判断（见它自己的 docstring），
            #   而 fill_limit_order 的契约是「要么成交、要么置 cancelled」——
            #   在那里“不成交”会被调用方计成撤单数，行为就不是我们想要的。
            #
            # ★★ 为什么要拦：不拦的话，玩家可以在熔断前挂一堆限价单，
            #   锁定期内集中成交 —— 等于熔断被静默绕过。
            #
            # ★★ 为什么是“保持 pending”而不是像 P4（余额不足）那样撤单：
            #   P4 与「开仓即爆」都是**永久**不可成交的条件（钱不会凭空回来、
            #   保证金率不会因为等待而变好），所以撤单是合理的；
            #   而熔断**按定义就是临时的**（最多 5 分钟，而挂单有效期 3 分钟）。
            #   玩家并没有在锁定期内做任何动作，把他们的挂单撤掉属于额外惩罚。
            #   保持 pending 的后果也自洽：解锁后若还没过期就会正常成交，
            #   过期则走上面第 1 步的过期分支。
            order_scope = market_circuit.scope_of(order.channel_id)
            if market_circuit.is_locked(order_scope, order.symbol):
                logger.info(
                    "限价单因行情熔断暂不成交（保持挂单）: order_id=%s %s 剩余 %ds",
                    order.id,
                    order.symbol,
                    market_circuit.remaining_seconds(order_scope, order.symbol),
                )
                continue

            # ---- 3) 达价 → 尝试成交 ----
            user = await session.get(User, order.user_id)
            if user is None:
                # 用户已不存在：撤单而不是留下悬空订单
                order.status = OrderStatus.CANCELLED
                order.cancelled_at = now
                cancelled += 1
                continue

            # ★★ 单笔隔离（本轮新增）：以前这里**没有** try/except ——
            #   任何一笔单在成交过程中抛异常（业务校验、行情缺失、脏数据……）
            #   都会直接中断**整批撮合**，让其他所有人的限价单这一 tick 全部不成交。
            #   更糟的是异常会被外层的 run_db_task 吞掉、只返回 (0,0,0)，
            #   日志里看不出是谁搞砸的。
            #   现在单笔失败只影响该笔（并显式记录），其余继续撮合 ——
            #   与强平巡检的“单个用户失败不影响其他人”是同一原则。
            try:
                result = await fill_limit_order(session, user, order)
            except Exception as exc:  # noqa: BLE001 - 单笔失败不影响其它限价单
                logger.error(
                    "限价单成交异常（已跳过该笔）: order_id=%s user_id=%s: %s",
                    order.id,
                    order.user_id,
                    exc,
                )
                continue

            if result is None:
                # 返回 None 有两种情形（都已在 fill_limit_order 内置为 cancelled）：
                #   · P4：余额不足
                #   · 本轮新增：开仓后保证金率会低于强平线（开仓即爆）
                # 因此文案不再写死“余额不足”（那样会把后一种情况说错）。
                cancelled += 1
                # ★ 余额要取**本单所属域**的钱包：
                #   日志里揠 user.balance 会把频道单的余额写成**大厅**的数 ——
                #   排查“为什么这笔没成交”时，那个数字会把人带到完全错误的方向。
                cancel_balance = await get_balance(session, user, order.channel_id)
                logger.info(
                    "限价单未成交被撤（余额不足或开仓即爆）: order_id=%s user_id=%s "
                    "channel=%s 余额 %s",
                    order.id,
                    order.user_id,
                    order.channel_id,
                    cancel_balance,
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
@dataclass
class LiquidationNotice:
    """一次强平的通告对象（巡检 → 通知广播的载体）。

    ★ 为什么需要这个类型，而不是像以前那样只传 user_id：
      巡检内部明明算出了 `result.action`（去向：buji/stay/rooftop）与
      `result.closed`（被平的持仓，**含强平价格**），却只把 user_id 返回出去，
      两者就被丢掉了 —— 结果自动强平这条**最常见**的路径
      从来不告诉前端玩家去了哪里，前端无法判断要不要显示上天台。
      把通知需要的一切打包成一个对象往回传，是修这个缺口的最小改法。
    """

    user_id: int
    #: ★★ 钱包域：None = Mode A（大厅）；数字 = 该频道（频道资金独立）。
    #:   为什么必须带上它：
    #:     · 前端需要知道“这次爆的是哪个钱包”才能把弹窗/遮罩显示在**对应的页面**；
    #:       在频道页收到大厅的爆仓通知而不知道域，就只能统一弹 —— 玩家会困惑。
    #:     · 同一个 tick 里同一个人可能在两个域各爆一次 → 两个通知，
    #:       不带 channel_id 它们看起来完全一样（连日志都分不清）。
    channel_id: Optional[int] = None
    #: 去向：buji / stay / rooftop
    #: ⚠️ **频道强平恒为 None**（服务层刻意不判去向，见 liquidation.finalize_liquidation）。
    #:    前端在频道页因此不会显示“上天台”按钮 —— 沙盒房间的爆仓不构成整局结局。
    action_code: Optional[str] = None
    #: 去向按钮文案（后端给的中文，前端直接用）
    action_label: Optional[str] = None
    #: 被平掉的持仓笔数
    closed_count: int = 0
    #: 本次强平的**平仓盈亏**（不含手续费；亏损时为负数）
    total_pnl: Decimal = Decimal("0")
    #: 本次强平产生的**手续费合计**（平仓各收一次）
    #: ★ 为什么必须单独带出来：弹窗要显示「净额」，
    #:   而净额 = total_pnl − 平仓费 − 开仓费。没有它就只能显示毛盈亏，
    #:   玩家会觉得“我明明只亏了 2.95，怎么余额少了更多”。
    total_fee: Decimal = Decimal("0")
    #: ★ 本次强平持仓的**开仓手续费分摊合计**（A140）。
    #:   开仓费在开仓时就已从余额扣掉，但它同样是“这一把亏掉的钱”的一部分：
    #:     账户真实减少 = −(total_pnl − total_fee − total_open_fee)
    #:   弹窗的大字必须用这个口径，否则会比账户变化少一个开仓费。
    #:   ⚠️ 与 total_fee 分开保存，合并后无法解释“平仓的手续费里怎么会有开仓的”。
    total_open_fee: Decimal = Decimal("0")
    #: 强平后余额（结算后的值，可能为负 = 资不抵债）
    balance_after: Decimal = Decimal("0")
    #: 强平后是否资不抵债（余额 < 0）
    is_insolvent: bool = False
    #: 被平持仓的**精简**明细（弹窗要显示强平价，故保留关键字段）
    closed: List[Dict[str, Any]] = field(default_factory=list)


async def scan_liquidations() -> List[LiquidationNotice]:
    """巡检全部未平仓持仓并强平（带快速失败保护）。

    :return: 本 tick 被强平的**通知对象**列表（含去向与强平明细）；DB 不可用时为空列表

    本函数是**薄外层**：DB 不可用时 2s 内返回空列表并进入熔断，
    避免爆仓巡检把 tick 拖死。具体规则见 _scan_liquidations_job。
    注意 fallback 用 None（而不是 []）—— 这样能区分
    「巡检过、确实没人该强平」与「压根没巡检」，调用方据此上报降级。

    ⚠️ 返回类型曾经是 List[int]（只有 user_id）—— 那把去向与强平价格全丢了，
       详见 LiquidationNotice 的说明。现在返回对象列表，调用方取 `.user_id`。
    """
    result = await run_db_task(
        _scan_liquidations_job,
        label="tick.liquidation_scan",
        fallback=None,
        allow_probe=False,
    )
    return [] if result is None else result


def _compact_closed(result: Any) -> List[Dict[str, Any]]:
    """把被平持仓压成给前端用的小对象（只保留弹窗需要展示的字段）。

    为什么不全量 `result.closed` 的 as_dict() 直接传：
      · 里面含 released_margin / remaining_quantity / reason 等前端弹窗用不到的量，
        白白撑大 WS 载荷；
      · `quantity` 等 Decimal 还要经 to_jsonable 转换，字段越多出错机会越多。
      前端真正需要的只有：哪个品种、什么方向、平了多少、**以什么价平的**、亏了多少。
    """
    items: List[Dict[str, Any]] = []
    for item in getattr(result, "closed", []) or []:
        try:
            items.append(
                {
                    "symbol": item.symbol,
                    "side": item.side.value if hasattr(item.side, "value") else str(item.side),
                    "quantity": float(item.quantity),
                    "close_price": float(item.close_price),
                    "open_price": float(item.open_price),
                    "pnl": float(item.pnl),
                }
            )
        except (AttributeError, TypeError, ValueError):
            # 跳过格式异常的条目，不让一条脏数据毁掉整条通知
            continue
    return items


async def _scan_liquidations_job() -> List[LiquidationNotice]:
    """强平巡检的实际执行体。

    实现要点：
      · **一次**查出所有未平仓持仓，再按 **(user_id, channel_id)** 聚合 ——
        避免每个用户/每个频道一次查询
      · 强平判定复用 liquidation.check_liquidation()（未触发时返回 None）
      · 单个用户强平失败不影响其他用户（内部 try/except）
      · 把 result.action 与 result.closed 一并带回（修复「通知丢去向」的缺口）

    ★★ 为什么聚合键是**二元组** (user_id, channel_id) 而不是只有 user_id：
      频道资金独立后，一个人同时可能有：
        · 一堆大厅仓（用 users.balance 判定）
        · 频道 1、频道 2 各一堆仓（各自用 channel_accounts 的钱判定）
      这是**三个独立的钱包、三份独立的保证金率**。
      若按 user_id 合并成一组（旧行为），就会出现：
        · 大厅钱多 → 拿它去对频道的仓 → **频道的仓永远不爆**；
        · 反之大厅的仓也会被动到不该有的缓冲。
      因此必须逐钱包域巡检。这不是“多一种情况”，而是“一个账户变成三个账户”。

    ★ 通知侧同理：`LiquidationNotice.channel_id` 会告诉前端“这次爆的是哪个钱包”，
      频道页才不会把大厅的爆仓弹窗当成本频道的。
    """
    async with session_scope() as session:
        stmt = select(Position).where(Position.status == PositionStatus.OPEN)
        positions: List[Position] = list((await session.execute(stmt)).scalars().all())
        if not positions:
            return []

        # 聚合键 = (user_id, channel_id)；channel_id 为 None 即大厅（Mode A）
        # 聚合键 = (user_id, channel_id, strategy_id)
        #   channel_id 为 None 即大厅（Mode A）；strategy_id 为 None 即手动仓。
        #
        # ★★ 为什么键里必须加 strategy_id（2026-10-16）：
        #   策略仓的保证金在 strategies.margin_pool 里，**从未从 users.balance 扣过**。
        #   若与手动仓合在一组，会拿主账户余额去算策略仓的保证金率 ——
        #   玩家钱多则策略仓永不爆、钱少则一开仓就爆，而且平仓的钱会回主账户。
        #   这是第三个钱包域（前两个是大厅与频道），必须像频道那样分开巡检。
        grouped: Dict[Tuple[int, Optional[int], Optional[int]], List[Position]] = defaultdict(list)
        for position in positions:
            grouped[(position.user_id, position.channel_id, position.strategy_id)].append(position)

        notices: List[LiquidationNotice] = []

        for (user_id, channel_id, strategy_id), scope_positions in grouped.items():
            user = await session.get(User, user_id)
            if user is None:
                continue
            try:
                if strategy_id is not None:
                    # ---- 策略仓：走专属巡检（钱回池子，平完置 liquidated）----
                    from app.models.strategy import Strategy
                    from app.services.liquidation import check_strategy_liquidation

                    strategy = await session.get(Strategy, strategy_id)
                    if strategy is None:
                        continue
                    result = await check_strategy_liquidation(
                        session, strategy, scope_positions
                    )
                    if result is not None:
                        # ★ 策略爆仓**不进大厅弹窗**：它的钱不是玩家的钱，
                        #   弹“你亏了 X”会把玩家吓到（实际他主账户一分没少）。
                        #   状态变化由策略面板自行呈现（status=liquidated）。
                        logger.warning(
                            "用户 %s 的策略 %s 爆仓：平仓 %d 笔，池子余额 %s",
                            user_id,
                            strategy_id,
                            len(result.closed),
                            result.balance_after,
                        )
                    continue

                result = await check_liquidation(
                    session, user, scope_positions, channel_id=channel_id
                )
            except Exception as exc:  # noqa: BLE001 - 单个用户/单个域失败不影响别人
                logger.error(
                    "用户 %s 在域 %s 强平失败: %s", user_id, channel_id, exc
                )
                continue

            if result is None:
                continue

            action = result.action
            action_code = action.code if action is not None else None
            notices.append(
                LiquidationNotice(
                    user_id=user_id,
                    # ★ 带上钱包域：前端据此决定弹窗归属（频道页只关心本频道的）
                    channel_id=channel_id,
                    action_code=action_code,
                    action_label=action.label if action is not None else None,
                    closed_count=len(result.closed),
                    total_pnl=money(result.total_pnl),
                    total_fee=money(result.total_fee),
                    total_open_fee=money(result.total_open_fee),
                    balance_after=money(result.balance_after),
                    is_insolvent=bool(result.is_insolvent),
                    closed=_compact_closed(result),
                )
            )
            logger.warning(
                "用户 %s 在域 %s 爆仓强平：平仓 %d 笔，余额 %s，去向 %s（%s）",
                user_id,
                channel_id,
                len(result.closed),
                result.balance_after,
                # 频道强平**不判去向**（action 为 None）—— 见 liquidation.finalize_liquidation
                action_code or "（频道：不判去向）",
                action.label if action is not None else "-",
            )

        return notices

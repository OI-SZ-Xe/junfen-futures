# 文件路径: backend/app/tasks/channel_tick_task.py
# 用途: 频道 tick 任务 —— 推进所有 running 的 Mode B / Mode C 频道，并广播行情。
#
# 为什么需要它
# ------------------------------------------------------------------
#   Mode A 的行情由 tasks/tick_task.py 推进（全局唯一一份）。
#   但 Mode B/C 是**每个频道一条独立行情**：
#     · Mode B：导演拖目标路径 + 随机扰动 → 价格会**自己慢慢动**（这正是它的卖点）
#     · Mode C：导演全手动 → tick 不产生变化（只有导演改价才动）
#   若没有这个任务，Mode B 频道就是一张静止的图，
#   「导演控趋势 + 随机扰动」完全体现不出来。
#
# 【为什么不用查库】
#   频道的运行状态缓存在 services/channel_engine 的注册表里（由
#   创建/开始/暂停/恢复/结束 这些写接口同步维护）。
#   本任务只遍历**内存注册表**，因此：
#     · 没有 DB 往返（也没必要为它加熔断守卫）
#     · 没进过注册表的频道不会被推进（不存在「启动即全量拉库」的尖峰）
#   注册表是进程内的：多副本部署时每个副本各自推进自己认识的频道，
#   这是当前阶段的明确取舍（与 ws/manager 同样），已登记在 docs/08。
#
# 【容错】
#   单个频道出错不影响其它频道（逐个 try/except 收集错误），
#   整个任务**永不抛异常** —— 它与 tick_task 同样跑在 500ms 热路径上。

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Dict, List, Tuple

from app.services import channel_engine, circuit_notify, market_circuit
from app.services.engine import now_ms

logger = logging.getLogger(__name__)

__all__ = [
    "ChannelTickStats",
    "run_channel_tick",
    "reset_channel_tick_state",
]


@dataclass
class ChannelTickStats:
    """一次频道 tick 的统计。"""

    channels: int = 0                                   # 推进的频道数
    delivered: int = 0                                  # 累计投递的连接数
    # ★ 本 tick 新触发熔断的 (频道ID, 品种)；频道ID 为 None 表示全局
    circuit_triggered: List[Tuple[int, str]] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)

    def as_dict(self) -> Dict[str, Any]:
        return {
            "channels": self.channels,
            "delivered": self.delivered,
            "circuit_triggered": [f"{cid}:{symbol}" for cid, symbol in self.circuit_triggered],
            "errors": list(self.errors),
        }


def reset_channel_tick_state() -> None:
    """重置任务状态（测试用）。当前无持久状态，保留接口以便日后扩展。"""


async def run_channel_tick() -> ChannelTickStats:
    """推进所有 running 频道一帧，并广播各自的新行情。

    :return: ChannelTickStats

    流程：
      1) `tick_all_running()` 同步算出各频道的新价（纯计算，无 I/O）
      2) 逐个异步广播（广播失败不影响其它频道）
    """
    stats = ChannelTickStats()

    # ---- 1. 一次性推进所有 running 频道（同步、无 I/O）----
    produced = channel_engine.tick_all_running()
    stats.channels = len(produced)

    if not produced:
        return stats

    ts = now_ms()

    # ---- 1.5 行情熔断（频道作用域）----
    # ★★ 为什么必须按频道各算一份（而不是共用全局的）：
    #   Mode B/C 是**每个频道一条独立行情**（见 services/channel_engine 文件头）。
    #   同一时刻频道 3 可能正在被导演插针 -20%，而 Mode A 平静无事 ——
    #   两者必须各自独立熔断（这是 Q3「频道模式也生效」的真正含义）。
    #
    # ★ 惰性恢复：频道引擎是按需创建的（ensure_engine），启动时注册表是空的，
    #   所以恢复只能在这里做 —— 每进程每频道只试一次（load_scopes_from_redis 自带记忆）。
    scopes = [market_circuit.scope_of(channel_id) for channel_id in produced]
    try:
        await market_circuit.load_scopes_from_redis(scopes)
    except Exception as exc:  # noqa: BLE001 - 恢复失败只影响窗口完整性
        logger.warning("频道熔断状态恢复失败（将从空窗口开始）：%s", exc)

    for channel_id, prices in produced.items():
        # ★ 逐个频道 try/except（与下面的广播循环同一原则）：
        #   一个频道的熔断逻辑出错不该让其它频道的熔断也停摆。
        try:
            scope = market_circuit.scope_of(channel_id)
            triggered = market_circuit.observe(scope, prices, now=ts)
            if triggered:
                stats.circuit_triggered.extend((channel_id, event.symbol) for event in triggered)
                await circuit_notify.publish_triggers(
                    triggered, lock_s=market_circuit.current_params().lock_s
                )
        except Exception as exc:  # noqa: BLE001
            stats.errors.append(f"circuit channel {channel_id}: {type(exc).__name__}: {exc}")
            logger.exception("频道 %s 熔断检查失败（行情不受影响）: %s", channel_id, exc)

    # 一次性把本批频道的历史/锁落 Redis（带限频，不可用时静默跳过）
    try:
        await market_circuit.persist_scopes(scopes, now=ts)
    except Exception as exc:  # noqa: BLE001 - 持久化失败不影响熔断本身
        logger.debug("频道熔断状态持久化失败（忽略）：%s", exc)

    # ---- 2. 逐个广播 ----
    for channel_id, prices in produced.items():
        try:
            delivered = await channel_engine.broadcast_prices(channel_id, prices, event_tag=None)
            stats.delivered += delivered
        except Exception as exc:  # noqa: BLE001 - 单个频道失败不影响其它
            stats.errors.append(f"channel {channel_id}: {type(exc).__name__}: {exc}")
            logger.warning("频道 %s 行情广播失败：%s", channel_id, exc)

    # 只在有连接时才打 info，否则 500ms 一条会把日志刷爆
    if stats.delivered:
        logger.debug(
            "频道行情已广播：%d 个频道，投递 %d 次（ts=%s）",
            stats.channels,
            stats.delivered,
            ts,
        )

    return stats

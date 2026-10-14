# 文件路径: backend/app/services/circuit_notify.py
# 用途: 行情熔断的**对外通知** —— 广播（WS）+ 生成新闻 + 落库（news 表）。
#
# 为什么单独一个模块
# ------------------------------------------------------------------
#   services/market_circuit.py 负责「判定与状态」（纯逻辑 + 内存 + Redis），
#   本模块负责「让玩家看见」。分开的好处：
#     · 熔断判定可以在没有 DB / 没有 WebSocket 的情况下被独立测试；
#     · 通知渠道以后要加（邮件/推送）时不必碰核心判定。
#
# ★ 为什么新闻必须**落库**（不能只广播）
#   这与 P1-5（导演公告只广播不落库）是**同一个坑**：
#   前端 `stores/channel.ts:fetchNews()` 会用接口数据**整体替换**本地新闻列表，
#   所以只广播不落库的消息在玩家刷新/重进频道后就**消失**了 ——
#   表现为「交易所明明停了我的牌，翻个页就查无此事」。
#   因此这里与 director 的事件路径保持同一套动作：广播 + 广播新闻 + 写 News 行。
#
# ★ 每项隔离
#   触发可能一批多个品种。写库属于**改账目类以外**的外部副作用：
#   一个品种的通知失败不该让其它品种的玩家收不到消息（与 tick_task 里
#   强平通知的逐项隔离同一原则）。

from __future__ import annotations

import logging
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence

from app.core.db_guard import run_db_task
from app.core.database import session_scope
from app.models.news import NEWS_KIND_SIGNAL, News
from app.services.broadcast import broadcast_circuit_breaker, broadcast_news
from app.services.engine import now_ms

logger = logging.getLogger(__name__)

__all__ = [
    "CIRCUIT_NEWS_SOURCE",
    "build_trigger_news",
    "publish_triggers",
    "publish_release",
]

#: 熔断新闻在 `news.source` 里的取值。
#: ★★ 与前端 `views/Channel/ChannelNews.vue` 的 `sourceLabel()` **必须同时改**：
#:    那个函数对未知 source 会**原样显示字符串**（即界面上出现英文 "exchange"）。
#:    本轮已同步在那边加了 `exchange → 交易所` 的映射。
CIRCUIT_NEWS_SOURCE: str = "exchange"


def _format_pct(pct: Any) -> str:
    """把涨跌幅格式化成一位小数的百分数（正负号保留语义）。"""
    from decimal import Decimal

    try:
        value = Decimal(str(pct))
    except Exception:  # noqa: BLE001 - 格式化失败不该影响通知
        return "?"
    return f"{abs(value) * 100:.1f}%"


def build_trigger_news(event: Any, *, lock_s: int) -> Dict[str, Any]:
    """构造一条熔断新闻（与 broadcast_news 期望的字段对齐）。

    :param event: TriggerEvent（services.market_circuit）
    :param lock_s: 锁定时长（秒）
    :return: {content, symbol, source, kind, ts}

    ★ 文案里为什么写「仍可平仓」：这是本功能最容易引起恐慌的点 ——
      玩家看到「暂停交易」会以为**连平仓都不行**，从而以为自己被锁死了。
      需求（Q2）明确平仓不受影响，那就必须在第一时间告诉玩家。
    """
    minutes = max(1, int(round(lock_s / 60)))
    action = "上涨" if event.is_up else "下跌"
    content = (
        f"【交易所】{event.symbol_name}（{event.symbol}）在 5 分钟窗口内{action} "
        f"{_format_pct(event.pct)}，波动过大，已暂停该品种新开仓 "
        f"{minutes} 分钟（期间仍可正常平仓）"
    )
    return {
        "content": content,
        "symbol": event.symbol,
        "source": CIRCUIT_NEWS_SOURCE,
        "kind": NEWS_KIND_SIGNAL,
        "ts": now_ms(),
    }


async def _persist_news(items: Sequence[Mapping[str, Any]], channel_id: Optional[int]) -> int:
    """把新闻写进 news 表（尽力而为，失败只记日志）。

    ★ 走 run_db_task：DB 不可用时 2s 内返回 0 并进入熔断，
      绝不把 run_tick 卡住（熔断新闻写不进去远不如行情停摆严重）。
    ★ channel_id 为 None = Mode A 全局新闻（news.channel_id 可空）。
    """

    async def _job() -> int:
        async with session_scope() as session:
            for item in items:
                session.add(
                    News(
                        channel_id=channel_id,
                        content=str(item.get("content", "")),
                        symbol=item.get("symbol"),
                        source=item.get("source"),
                        kind=str(item.get("kind") or NEWS_KIND_SIGNAL),
                        ts=int(item.get("ts") or now_ms()),
                    )
                )
        return len(items)

    saved = await run_db_task(
        _job, label="circuit.persist_news", fallback=0, allow_probe=False
    )
    return int(saved or 0)


async def publish_triggers(events: Iterable[Any], *, lock_s: int) -> int:
    """发布一批**新触发**的熔断：WS 事件 + 新闻（广播 + 落库）。

    :return: 成功发出通知的条数（用于统计/日志）

    ★ 逐项隔离：单个品种的通知失败不影响其它品种（见文件头说明）。
    """
    sent = 0
    for event in events:
        try:
            # ---- 1) 状态变更事件（前端据此立刻禁用按钮 + 弹提示）----
            await broadcast_circuit_breaker(
                event.as_payload(),
                channel_id=event.channel_id or 0,
            )

            # ---- 2) 新闻（广播 + 落库）----
            item = build_trigger_news(event, lock_s=lock_s)
            await broadcast_news([item], ts=item["ts"], channel_id=event.channel_id or 0)
            await _persist_news([item], event.channel_id)

            sent += 1
            logger.warning(
                "行情熔断触发：%s %s 窗口涨跌幅 %.4f（scope=%s，解锁时间 %s）",
                event.symbol,
                event.symbol_name,
                float(event.pct),
                event.scope,
                event.locked_until,
            )
        except Exception as exc:  # noqa: BLE001 - 单个品种失败不影响其它
            logger.error("熔断通知发送失败（已跳过该品种）symbol=%s: %s", event.symbol, exc)
    return sent


async def publish_release(
    symbols: Sequence[str],
    *,
    scope: str,
    channel_id: Optional[int],
    reason: str,
) -> int:
    """发布**解除**通知（手动解锁；自动到期由前端倒计时归零体现）。

    :param reason: manual_director / manual_admin（写进载荷与日志，便于区分追责）
    :return: 发出的事件条数

    ★ 为什么自动到期**不**广播：
      自动到期时前端早已通过 tick.locked 把倒计时跑到 0（每帧自我纠正），
      再发一条“解除了”是纯噪音；而且 tick 频率是 500ms，
      到期那一刻**必然**有一帧把它带成空字典。手动解锁则必须发 ——
      它可能比预期提前很多，此时前端倒计时还在走，不通知就等于按钮没反应。
    """
    sent = 0
    for symbol in symbols:
        try:
            await broadcast_circuit_breaker(
                {
                    "symbol": symbol,
                    "released": True,
                    "reason": reason,
                    "scope": scope,
                },
                channel_id=channel_id or 0,
            )
            sent += 1
        except Exception as exc:  # noqa: BLE001
            logger.error("熔断解除通知发送失败（已跳过）symbol=%s: %s", symbol, exc)
    if sent:
        logger.info("行情熔断已解除并通知：scope=%s 品种=%s 原因=%s", scope, list(symbols), reason)
    return sent

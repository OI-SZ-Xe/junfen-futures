# 文件路径: backend/app/tasks/dividend_task.py
# 用途: 分红调度任务 —— 按各自间隔发放班级现货与体育的分红。
#
# 设计说明（文字版 5.7 / 9.1 / 9.2）
# ------------------------------------------------------------------
#   班级（素养 / 平行 / 差班）：**每 5 分钟**一次
#   体育（PE）：              **每 10 分钟**一次
#
# 【为什么一个任务管两个间隔】
#   调度器每 5 分钟唤醒一次本任务；班级每轮都发，体育则判断「距上次满 10 分钟」才发。
#   这样只注册一个 job 就能同时满足两种间隔，避免为体育单独开一条 10 分钟的时间线
#   （两条时间线各自漂移，会导致「体育分红时而早时而晚」）。
#
# 【间隔数字的来源（P10 已改）】
#   间隔与比例全部取自 services/dividend.py 的规则查询函数
#   （dividend_interval_s / dividend_rate），它们会叠加 core/config.py 的配置，
#   本文件不重复写 300 / 600 这些常量，避免改一处漏一处。
#
# ⚠️ **必须运行期求值，不能写成模块级常量**（docs/08 的 A29）：
#   CLASS_INTERVAL_S 原本在模块**导入时**就调用 dividend_interval_s() 求值。
#   一旦分红间隔可配置，它就会永远停在「导入那一刻」的值 ——
#   改配置不生效，而且日志里显示的仍是旧间隔，属于最难排查的一类 bug。
#   因此改为两个函数，在 run_dividend_task() 内调用。

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Dict, List, Optional

from sqlalchemy import select

from app.core.config import get_settings
from app.core.database import session_scope
from app.core.db_guard import run_db_task
from app.models.base import ChannelStatus
from app.models.channel import Channel
from app.services.broadcast import notify_dividend
from app.services.dividend import (
    SCOPE_CLASS,
    SCOPE_PE,
    DividendResult,
    distribute_dividend,
    dividend_interval_s,
)
from app.services.engine import now_ms
from app.services.position import money

logger = logging.getLogger(__name__)

__all__ = [
    "CLASS_INTERVAL_S",
    "PE_INTERVAL_S",
    "class_interval_s",
    "pe_interval_s",
    "DividendTaskStats",
    "run_dividend_task",
    "reset_dividend_state",
    "dividend_schedule_snapshot",
]


def class_interval_s() -> int:
    """班级分红的间隔（秒）—— **运行期读取**，因此可用环境变量调。

    取三个班级中最小的间隔（三者目前都是 300s；若日后只调其中一个，
    以最小者为唤醒依据才能保证「改了配置的那个班」不被落掉）。
    """
    return min(dividend_interval_s(symbol) for symbol in SCOPE_CLASS)


def pe_interval_s() -> int:
    """体育分红的间隔（秒）—— 运行期读取。"""
    return dividend_interval_s(SCOPE_PE[0])


# 保留这两个名字作**默认值快照**（供文档/监控展示与向后兼容），
# 但调度逻辑**不得**再用它们 —— 它们是导入时刻的冻结值。
CLASS_INTERVAL_S: int = class_interval_s()
PE_INTERVAL_S: int = pe_interval_s()


# ===========================================================================
# 调度状态
# ===========================================================================
@dataclass
class _DividendState:
    """分红调度内部状态（进程级单例）。"""

    ready: bool = False
    last_class_ms: int = 0
    last_pe_ms: int = 0


_state = _DividendState()


def reset_dividend_state() -> None:
    """重置调度状态（测试用、或服务器重启后重新开始计时）。"""
    global _state
    _state = _DividendState()


def dividend_schedule_snapshot(now: Optional[int] = None) -> Dict[str, Any]:
    """分红调度状态快照（供只读接口展示「下次分红倒计时」）。

    ★ 为什么需要它（第 6 例「数据在内存、只缺出口」）
      `_state.last_class_ms / last_pe_ms` 就是**分红是否到点的真实依据**
      （见 run_dividend_task 的两个 if 判断），但它们活在进程内存里，
      没有任何接口能读到。
      玩家端的「下次分红倒计时」若靠**审计日志**推算，会在
      「本期无人持有 → 不发钱 → 不写日志」时彻底失真 ——
      因为那种情况下**根本没有日志**（distribute_dividend 在 involved 为空时直接返回）。
      所以必须读这里的真实计时基准。

    ★ 与 channel_engine.registry_snapshot() 是同一做法：
      进程内状态由自己模块提供快照函数，而不是把私有变量暴露出去。

    :param now: 当前 epoch 毫秒（不传则取 now_ms()，便于测试固定时间）
    :return: 含两条时间线与「距下次还有多少秒」的字典

    ⚠️ `initialized=False` 表示调度器还没跑过第一轮（刚启动或未启用调度器）：
       此时 last_*_ms 为 0，不能拿它算倒计时 —— 调用方应显示「未知」
       而不是一个大负数或 1970 年的时间。
    """
    stamp = int(now) if now is not None else now_ms()
    class_interval = class_interval_s()
    pe_interval = pe_interval_s()

    def _seconds_until(last_ms: int, interval_s: int) -> Optional[int]:
        """距下次发放还有多少秒（未初始化返回 None）。

        结果**允许为 0**（已到点但调度器还没醒来），不允许为负：
        到点却没发（如上一轮 DB 不可用跳过了）时夹到 0，语义是「随时会发」。
        """
        if not _state.ready or last_ms <= 0:
            return None
        remaining = (last_ms + interval_s * 1000 - stamp) / 1000
        return max(0, int(round(remaining)))

    return {
        "initialized": _state.ready,
        "class_interval_s": class_interval,
        "pe_interval_s": pe_interval,
        "class_last_ms": _state.last_class_ms or None,
        "pe_last_ms": _state.last_pe_ms or None,
        "class_next_in_seconds": _seconds_until(_state.last_class_ms, class_interval),
        "pe_next_in_seconds": _seconds_until(_state.last_pe_ms, pe_interval),
    }


# ===========================================================================
# 结果对象
# ===========================================================================
@dataclass
class DividendTaskStats:
    """一次分红调度执行的统计。"""

    ran_class: bool = False
    ran_pe: bool = False
    results: List[DividendResult] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)
    # 因 DB 不可用/被关闭而跳过的分红步（降级运行，不算错误）
    db_skipped: List[str] = field(default_factory=list)

    @property
    def total_paid(self) -> float:
        """本次实际发出的分红总额。"""
        return float(sum((result.total_dividend for result in self.results), 0))

    def as_dict(self) -> Dict[str, Any]:
        return {
            "ran_class": self.ran_class,
            "ran_pe": self.ran_pe,
            "total_paid": self.total_paid,
            "details": [result.as_dict() for result in self.results],
            "db_skipped": list(self.db_skipped),
            "errors": list(self.errors),
        }


# ===========================================================================
# 主入口
# ===========================================================================
async def _run_scope_job(scope: str, channel_id: Optional[int], now: int) -> DividendResult:
    """执行**某一个钱包域**的一次分红（班级 / 体育）。

    :param scope:      class / pe
    :param channel_id: None = Mode A（大厅）；数字 = 该频道

    ★★ 为什么抽成一个小函数而不是在两个分支里各写一遍 session_scope：
      本函数现在要被调用 **（域个数）× 2** 次（大厅 + 每个频道），
      复制两份×N 处之后，“数据库不可用时要 fallback”这类约定
      就会在某一份里漏掉（而漏掉不会报错，只会默默不降级）。
    """
    async with session_scope() as session:
        return await distribute_dividend(
            session, scope=scope, now=now, channel_id=channel_id
        )


async def _active_channel_ids() -> List[int]:
    """取“还活着”的频道 ID 列表（waiting / running / paused）。

    ★ 为什么要排除已结束（ended）的频道：
      结束后玩家不能再交易，往那个钱包里发钱没有任何意义；
      而“结束”是导演的主动动作，不是临时状态。
    ★ 为什么 paged 也要包含（waiting / paused）：
      分红本来就是**持仓收益**，只要他还拿着仓就应当到账；
      暂停只是不能下单，而不是“事情不算数了”。
    ★ 数据库不可用时返回**空列表**（而不是报错）：
      那意味着“本轮只发大厅那一份”，与旧行为完全一致 ——
      频道分红缺失是可见的（玩家会报），比整个任务崩掉好。
    """
    async def _job() -> List[int]:
        async with session_scope() as session:
            rows = await session.execute(
                select(Channel.id).where(
                    Channel.status.in_(
                        [ChannelStatus.WAITING, ChannelStatus.RUNNING, ChannelStatus.PAUSED]
                    )
                )
            )
            return [int(value) for value in rows.scalars().all()]

    result = await run_db_task(_job, label="dividend.channels", fallback=None)
    return [] if result is None else list(result)


async def run_dividend_task() -> DividendTaskStats:
    """执行一次分红调度（由调度器每 5 分钟调用一次）。

    本函数**永不抛异常**：任何失败都会被捕获并记录，让调度器继续运行。

    ★★ 频道资金独立后：分红必须**按钱包域逐个发**（大厅一次 + 每个频道一次）。
      理由：分红的钱是从钱包里进出的（收 = 持仓所在域的钱包；扣 = 亏损发生域的钱包），
      混在一起算就会把频道的分红发到大厅钱包（违反 D3）。
      详见 services/dividend.distribute_dividend 的说明。
    """
    stats = DividendTaskStats()
    now = now_ms()

    # P10：**在本次调用里**取间隔（而不是用模块级常量），否则改配置不生效
    class_interval = class_interval_s()
    pe_interval = pe_interval_s()

    # ---- 首次运行：把两个计时基准对齐到现在，避免启动瞬间立刻分红 ----
    if not _state.ready:
        _state.last_class_ms = now
        _state.last_pe_ms = now
        _state.ready = True
        logger.info(
            "分红调度已初始化：班级每 %d 秒、体育每 %d 秒发放",
            class_interval,
            pe_interval,
        )
        return stats

    # 本次要处理的全部钱包域：None（大厅） + 还活着的频道。
    # ⚠️ 只在**确实要发**时才去查频道列表（否则每 5 秒一次的调度里
    #    会有一半以上的轮次白白多发一次查询）。
    need_class = now - _state.last_class_ms >= class_interval * 1000
    need_pe = now - _state.last_pe_ms >= pe_interval * 1000
    scopes: List[Optional[int]] = []
    if need_class or need_pe:
        # None 永远排第一：大厅那一份必须与改制前完全一致地先发
        scopes = [None]
        scopes.extend(await _active_channel_ids())

    # ---- 1) 班级分红（默认每 5 分钟）----
    if need_class:
        stats.ran_class = True
        _state.last_class_ms = now

        for channel_id in scopes:
            label = f"dividend.class.{channel_id if channel_id is not None else 'modeA'}"
            try:
                # run_db_task：DB 不可用时 2s 内返回 None 并熔断，不拖住调度器
                result = await run_db_task(
                    lambda cid=channel_id: _run_scope_job("class", cid, now),  # type: ignore[misc]
                    label=label,
                    fallback=None,
                )
            except Exception as exc:  # noqa: BLE001 - 非连接类异常（业务/代码缺陷）
                logger.exception(
                    "班级分红失败（channel=%s）: %s", channel_id, exc
                )
                stats.errors.append(label)
            else:
                if result is None:
                    stats.db_skipped.append(label)
                else:
                    stats.results.append(result)
                    _log_result(result)
                    await _notify_participants(result)

    # ---- 2) 体育分红（默认每 10 分钟）----
    if need_pe:
        stats.ran_pe = True
        _state.last_pe_ms = now

        for channel_id in scopes:
            label = f"dividend.pe.{channel_id if channel_id is not None else 'modeA'}"
            try:
                result = await run_db_task(
                    lambda cid=channel_id: _run_scope_job("pe", cid, now),  # type: ignore[misc]
                    label=label,
                    fallback=None,
                )
            except Exception as exc:  # noqa: BLE001
                logger.exception("体育分红失败（channel=%s）: %s", channel_id, exc)
                stats.errors.append(label)
            else:
                if result is None:
                    stats.db_skipped.append(label)
                else:
                    stats.results.append(result)
                    _log_result(result)
                    await _notify_participants(result)

    return stats


# ===========================================================================
# 分红通知（补完「已设计但永远不会触发」的功能）
# ===========================================================================
async def _notify_participants(result: DividendResult) -> None:
    """推送一轮分红的**全部个人通知**：到账（受益者）+ 分摊（纯出资者）。

    ★ 为什么放在任务里而不是 `services/dividend.distribute_dividend` 里：
      · 推送是**副作用**，而 distribute_dividend 只负责算钱 + 改余额（且只 flush）；
      · 本函数在 `session_scope()` **退出之后**调用 —— 那时事务已提交，
        不会出现“推送了却回滚了”的假通知（玩家看到 +100 但余额没变）。

    ★ 频率（已核实）：
      班级每 **5 分钟**、体育每 **10 分钟** → 每人每轮**最多 1 条**
      （同一个人的多个班级持仓已在 distribute_dividend 里按 user_id 合并）。

    ★★ A118（本轮补）：**只被扣钱、没拿到分红的玩家以前收不到任何通知**。
      分红资金池的规则是「先扣亏损者，不够系统补」—— 于是浮亏者的余额会
      **静默变少**。它与 P0（保证金率）是同一类问题，但更隐蔽：
        · 没有报错、没有日志（对玩家而言）、界面上也没有任何东西动；
        · 玩家只会发现“余额对不上”，然后怀疑自己算错了。
      现在这类玩家会收到一条 `event_type='dividend_deducted'`（标题「分红分摊」）
      的 Toast，金额为**负数**。

    ★ 两类通知**互斥不重复**：
      每个玩家每轮**最多一条**通知（按 user_id 合并后遍历），
      否则同一个人的余额变化会被说两遍，反而像是系统扣了两次。

    ★★ `event_type` 与 `amount` 都跟 **净额**（received − deducted）走：

      | 情形 | event_type | amount | 文案 |
      |:--|:--|:--|:--|
      | 只收 | `dividend` | +received | 分红到账 +50.00 |
      | 收 + 扣，净入 | `dividend` | **+net** | 到账 +50.00（分摊 -20.00，净 +30.00） |
      | 收 + 扣，净出 | `dividend_deducted` | **-net** | 同上，标题为「分红分摊」 |
      | 只扣 | `dividend_deducted` | -deducted | 分红分摊 -50.00（…） |

      ★ 为什么不用“收到就一律算 dividend”：
        否则“既收又扣且净出”的人会看到 **标题写着「到账」、金额写着 +50，
        而余额实际减少了 50** —— 同一个屏幕上的三个信号互相矛盾，
        玩家只会认为系统坏了。
      ★ 因此本函数的契约是：**`amount` 永远等于该玩家本轮真实的余额变化**，
        `event_type` 永远与 `amount` 的正负一致。前端不用自己做减法。
    """
    scope_label = "班级" if result.scope == "class" else ("体育" if result.scope == "pe" else "")
    deductions = result.plan.deductions if result.plan is not None else {}

    # 按 user_id 合并成一个集合：保证每人每轮**最多一条**通知
    involved = sorted(set(result.recipients) | set(deductions))

    for user_id in involved:
        received = result.recipients.get(user_id, Decimal("0"))
        deducted = deductions.get(user_id, Decimal("0"))
        if received <= 0 and deducted <= 0:
            continue

        net = money(received - deducted)

        # ---- 文案：把两个数都写出来（玩家要能自己对上余额）----
        if received > 0 and deducted > 0:
            content = (
                f"{scope_label}分红到账 +{received:.2f}"
                f"（同轮分摊亏损 -{deducted:.2f}，净 {net:+.2f}）"
            )
        elif received > 0:
            content = f"{scope_label}分红到账 +{received:.2f}"
        else:
            content = (
                f"{scope_label}分红分摊 -{deducted:.2f}"
                f"（本期持仓浮亏，按规则由亏损者承担）"
            )

        # ---- 分类与符号都跟净额走（见 docstring 的契约表）----
        if net >= 0:
            event_type = "dividend"
        else:
            event_type = "dividend_deducted"

        try:
            delivered = await notify_dividend(
                user_id,
                content=content,
                # ★ 符号即现金流方向：正=钱进、负=钱出（且永远等于余额变化）
                amount=net,
                scope=result.scope,
                # 两个明细都附上（可供“分红明细”页结构化展示，不用解析文案）
                received=received if received > 0 else None,
                deducted=deducted if deducted > 0 else None,
                ts=result.ts,
                event_type=event_type,
                # ★ 钱包域（频道资金独立）：把这条分红通知归到对应的页面
                channel_id=result.channel_id,
            )
            if delivered == 0:
                # 推送 0 条是**正常**的：玩家此刻可能没开着页面（没连接）
                logger.debug("分红通知未送达（玩家离线？）: user=%s", user_id)
        except Exception as exc:  # noqa: BLE001 - 推送失败绝不影响分红已入账的事实
            logger.warning("分红通知发送失败（已忽略）user=%s: %s", user_id, exc)


def _log_result(result: DividendResult) -> None:
    """记录一次分红的结果（含资金来源明细 + 挂机惩罚明细）。"""
    # ★ 日志带钱包域：一个 tick 里可能连发【大厅 + N 个频道】的多份结果，
    #   不带 channel 的话日志会变成一堆看起来重复的行。
    scope_label = f"{result.scope}@{'modeA' if result.channel_id is None else result.channel_id}"
    if result.total_dividend <= 0:
        logger.info("分红（%s）：本期无人持有，未发放", scope_label)
        return

    logger.info(
        "分红（%s）已发放：总额 %s，受益 %d 人 / %d 笔持仓，扣亏损者 %s，系统补 %s",
        scope_label,
        result.total_dividend,
        len(result.recipients),
        result.position_count,
        result.deducted_total,
        result.system_covered,
    )

    _log_offline_penalties(result)


def _log_offline_penalties(result: DividendResult) -> None:
    """逐人打印挂机惩罚（不发通知，只写日志）。

    ★ 为什么要逐人一条：这是**静默扣减**（玩家离线时根本没人在看界面），
      事后玩家来问“为什么我这轮分红少了 90%”时，唯一能回答的就是这行日志。
      因此两个数都要打出来（原始 → 实发），而不只是打“×0.1”。

    ★ 为什么**不**写进审计日志的额外字段就算完：审计日志只有超管能查，
      而这一行是运维/开发排查时最先看到的东西（两者互补，都要有）。

    ⚠️ 本函数只写日志，**不做任何判定**：谁被打折、打几折已由
      services/dividend 在算钱时确定（单一真源），这里只做展示。
    """
    if not result.offline_discounts:
        return

    multiplier = str(get_settings().OFFLINE_INCOME_MULTIPLIER)
    scope_label = f"{result.scope}@{'modeA' if result.channel_id is None else result.channel_id}"
    for user_id, forgone in sorted(result.offline_discounts.items()):
        paid = result.recipients.get(user_id, Decimal("0.0000"))
        # 原始应收 = 实发 + 少发（见 DividendResult.offline_discounts 的契约）
        raw = money(paid + forgone)
        logger.info(
            "分红（%s）玩家 %s 离线，分红 %s → %s（×%s，本期少发 %s）",
            scope_label,
            user_id,
            _fmt(raw),
            _fmt(paid),
            multiplier,
            _fmt(forgone),
        )


def _fmt(amount: Decimal) -> str:
    """金额的日志显示格式（2 位小数，带符号意义清楚）。"""
    return f"{money(amount):.2f}"

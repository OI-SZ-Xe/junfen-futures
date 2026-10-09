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

from app.core.database import session_scope
from app.core.db_guard import run_db_task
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
async def run_dividend_task() -> DividendTaskStats:
    """执行一次分红调度（由调度器每 5 分钟调用一次）。

    本函数**永不抛异常**：任何失败都会被捕获并记录，让调度器继续运行。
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

    # ---- 1) 班级分红（默认每 5 分钟）----
    if now - _state.last_class_ms >= class_interval * 1000:
        stats.ran_class = True
        _state.last_class_ms = now

        async def _job_class() -> DividendResult:
            async with session_scope() as session:
                return await distribute_dividend(session, scope="class", now=now)

        try:
            # run_db_task：DB 不可用时 2s 内返回 None 并熔断，不拖住调度器
            result = await run_db_task(_job_class, label="dividend.class", fallback=None)
        except Exception as exc:  # noqa: BLE001 - 非连接类异常（业务/代码缺陷）
            logger.exception("班级分红失败: %s", exc)
            stats.errors.append("class")
        else:
            if result is None:
                stats.db_skipped.append("class")
            else:
                stats.results.append(result)
                _log_result(result)
                await _notify_participants(result)

    # ---- 2) 体育分红（默认每 10 分钟）----
    if now - _state.last_pe_ms >= pe_interval * 1000:
        stats.ran_pe = True
        _state.last_pe_ms = now

        async def _job_pe() -> DividendResult:
            async with session_scope() as session:
                return await distribute_dividend(session, scope="pe", now=now)

        try:
            result = await run_db_task(_job_pe, label="dividend.pe", fallback=None)
        except Exception as exc:  # noqa: BLE001
            logger.exception("体育分红失败: %s", exc)
            stats.errors.append("pe")
        else:
            if result is None:
                stats.db_skipped.append("pe")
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
            )
            if delivered == 0:
                # 推送 0 条是**正常**的：玩家此刻可能没开着页面（没连接）
                logger.debug("分红通知未送达（玩家离线？）: user=%s", user_id)
        except Exception as exc:  # noqa: BLE001 - 推送失败绝不影响分红已入账的事实
            logger.warning("分红通知发送失败（已忽略）user=%s: %s", user_id, exc)


def _log_result(result: DividendResult) -> None:
    """记录一次分红的结果（含资金来源明细）。"""
    if result.total_dividend <= 0:
        logger.info("分红（%s）：本期无人持有，未发放", result.scope)
        return

    logger.info(
        "分红（%s）已发放：总额 %s，受益 %d 人 / %d 笔持仓，扣亏损者 %s，系统补 %s",
        result.scope,
        result.total_dividend,
        len(result.recipients),
        result.position_count,
        result.deducted_total,
        result.system_covered,
    )

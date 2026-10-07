# 文件路径: backend/app/core/circuit.py
# 用途: 通用「快速失败 + 熔断 + 日志降噪」组件 —— 供数据库（db_guard）与 Redis（redis_guard）共用。
#
# 为什么抽成通用组件
# ------------------------------------------------------------------
# 修 DB 卡死问题时量到：Redis 有**完全相同**的隐患，而且更危险 ——
# tick 第 2 步（写最新价 + 追加 K 线）是行情主路径，它没有 db_guard 保护。
# 实测 Redis 未启动时（redis-py 默认会重试 + 指数退避）：
#     hset      4.108s
#     ping      4.104s
#     pipeline  4.095s
# 每 tick 白等 4 秒 → 与 DB 问题一样会触发 APScheduler 的 max_instances=1 保护、
# 日志被 skip 刷屏。加上 socket 超时 + 关重试后降到 2.0s，但仍远超 500ms 的 tick 间隔，
# 所以**必须**配合熔断（首次失败后后续调用零开销跳过）。
#
# 为避免把同一套逻辑写两遍（一处改了另一处忘改），这里抽成 CircuitBreaker，
# db_guard 与 redis_guard 各自持有一个实例，对外暴露领域化的函数名。
#
# 【为什么用进程内状态而不是 Redis/ZSET 之类】
#   触发熔断的场景恰恰是「依赖不可用」。用 Redis 记录 DB 的状态会造成
#   「记录故障的那一步本身也失败」的循环依赖；用 Redis 记录 Redis 自身的状态更荒谬。
#   代价：每个进程各自熔断（多副本下各熔各的，行为仍正确）。

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Dict, Optional, TypeVar

from sqlalchemy.exc import DisconnectionError, InterfaceError, OperationalError

T = TypeVar("T")

# 故障持续期间的提醒间隔（秒）：避免依赖长期不可用却只有一条日志
REMINDER_INTERVAL_S: float = 300.0


# ===========================================================================
# 连接类异常判定
# ===========================================================================
# 实测遇到过的具体类型：
#   · 端口拒绝  → ConnectionRefusedError / WinError 1225（OSError + ConnectionError 子类）
#   · 丢包黑洞  → OSError(WinError 121)，或被我们截断成 asyncio.TimeoutError
#   · 服务端断连 → sqlalchemy.exc.OperationalError / InterfaceError / DisconnectionError
#   · Redis 不可用 → redis.exceptions.ConnectionError / TimeoutError（都是 OSError/ConnectionError 系）
_CONNECTIVITY_ERRORS: tuple = (
    asyncio.TimeoutError,
    TimeoutError,      # 3.11+ 与 asyncio.TimeoutError 同物，保留以兼容 3.10
    ConnectionError,
    OSError,           # ConnectionRefusedError / 各类 WinError / redis ConnectionError 都属此类
    InterfaceError,
    OperationalError,  # SQLAlchemy 对连接拒绝/服务端断开的包装
    DisconnectionError,
)


def is_connectivity_error(exc: BaseException) -> bool:
    """判断异常是否表示「连不上/断连」（而非 SQL、业务逻辑或数据错误）。

    ★ 为什么要区分：若把「业务代码写错抛的 ValueError」也当成依赖不可用，
      就会把一个代码缺陷伪装成基础设施故障 —— 熔断 30s、相关任务全停，
      而真正的 bug 被静默掩盖。因此只有连接类异常才触发熔断，
      其余异常原样抛给调用方（由调用方记录为真正的 error）。
    """
    return isinstance(exc, _CONNECTIVITY_ERRORS)


def summarize_error(exc: BaseException) -> str:
    """把异常压成一行摘要（避免超长堆栈污染日志）。"""
    text = str(exc).strip().replace("\n", " ")
    if len(text) > 160:
        text = text[:157] + "..."
    return f"{type(exc).__name__}: {text}" if text else type(exc).__name__


# ===========================================================================
# 状态
# ===========================================================================
@dataclass
class BreakerState:
    """熔断器的可观测状态。"""

    available: bool = True
    enabled: bool = True
    failures: int = 0
    skipped_total: int = 0
    probes: int = 0
    last_error: str = ""
    last_failure_wall: float = 0.0
    unavailable_since: Optional[float] = None  # 首次进入不可用的单调时刻（用于报告总时长）
    # ★ 下一次允许「探针」的时刻。必须与 unavailable_since 分开：
    #   曾经用「距首次失败时间 ≥ 冷却期」判定，导致冷却期一过就**每次都放行」，
    #   等于每个 tick 都去真连一次依赖（各卡 2s），熔断完全失效。
    #   真实故障复现（无 PG / 无 Redis 跑 uvicorn）时，日志出现 186 次
    #   maximum number of running instances reached —— 就是这个 bug。
    next_probe_at: Optional[float] = None


# ===========================================================================
# 熔断器
# ===========================================================================
class CircuitBreaker:
    """针对某个外部依赖的熔断器。

    :param dependency:  依赖名（中文，用于日志，如 "数据库" / "Redis"）
    :param marker_prefix: 告警文案前缀（默认同 dependency）。
                          单独设置是为了让中英混排可读：数据库类用 "数据库"，
                          Redis 用 "Redis "（带空格）→ 告警为 "Redis 不可用…"。
                          它同时保证模块导出的 *_UNAVAILABLE_LOG_MARKER 常量
                          与实际生成的文案**完全对得上**（否则按关键词过滤会失效）。
    :param logger:      日志器（各领域模块传自己的 logger，便于按模块过滤）
    :param timeout_getter:   () -> float，单个任务的硬超时（秒）
    :param cooldown_getter:  () -> float，熔断冷却期（秒）
    :param enabled_getter:   () -> bool，总开关（如 settings.ENABLE_DB_TASKS）；
                             Redis 没有开关，传 lambda: True
    :param marker_prefix: 见上（告警/恢复文案前缀）
    :param probe_timeout_getter: () -> float，**探针专用**的短超时（秒）。
                             探针只是问「你回来了吗」，不需要等完整业务超时；
                             如果探针也等 2s，就仍会把 tick 卡住（真实复现里正是如此）。
    """

    def __init__(
        self,
        *,
        dependency: str,
        logger: logging.Logger,
        timeout_getter: Callable[[], float],
        cooldown_getter: Callable[[], float],
        enabled_getter: Callable[[], bool],
        marker_prefix: Optional[str] = None,
        probe_timeout_getter: Optional[Callable[[], float]] = None,
    ) -> None:
        self.dependency = dependency
        self.logger = logger
        self._timeout_getter = timeout_getter
        self._cooldown_getter = cooldown_getter
        self._enabled_getter = enabled_getter
        self._probe_timeout_getter = probe_timeout_getter
        self._marker_prefix = marker_prefix if marker_prefix is not None else dependency
        self.state = BreakerState()
        self._last_reminder: Optional[float] = None

    # ---- 日志文案（模块级常量可作为子串被匹配，便于测试与告警） ----
    @property
    def unavailable_marker(self) -> str:
        return f"{self._marker_prefix}不可用"

    @property
    def recovered_marker(self) -> str:
        return f"{self._marker_prefix}已恢复"

    # ---- 查询 ----
    def enabled(self) -> bool:
        return bool(self._enabled_getter())

    @property
    def available(self) -> bool:
        return self.state.available

    def usable(self) -> bool:
        """当前是否应尝试访问该依赖（供调用方在发起前预判）。"""
        return self.enabled() and self.state.available

    def timeout(self) -> float:
        return float(self._timeout_getter())

    def cooldown(self) -> float:
        return float(self._cooldown_getter())

    def probe_timeout(self) -> float:
        """探针硬超时：默认取 min(正常超时, 0.5s)。

        ★ 为什么要单独给探针一个短超时：
          探针仍然在 tick 热路径上被触发（tick 每 500ms 一次），
          若探针也等满 2s，那么在探针时刻就会有 2s × 依赖个数 的卡顿，
          期间若干个 tick 被 APScheduler 跳过、行情短暂不动。
          真实复现中，正是这一点造成每 30s 一批 skip 告警。
          健康时一次探针（如 SELECT 1 / PING）只需毫秒，0.5s 绰绰有余。
        """
        if self._probe_timeout_getter is not None:
            return float(self._probe_timeout_getter())
        return min(self.timeout(), 0.5)

    # ---- 状态迁移 ----
    def mark_success(self, reason: str = "") -> None:
        """标记依赖可用。仅在**从不可用恢复**时打一条 INFO。"""
        if not self.state.available:
            down_for = time.monotonic() - (self.state.unavailable_since or time.monotonic())
            self.logger.info(
                "%s，任务恢复运行（中断 %.0fs，期间跳过 %d 次，探针 %d 次）%s",
                self.recovered_marker,
                down_for,
                self.state.skipped_total,
                self.state.probes,
                f" [{reason}]" if reason else "",
            )

        self.state.available = True
        self.state.unavailable_since = None
        self.state.next_probe_at = None
        self.state.probes = 0
        self._last_reminder = None

    def mark_unavailable(self, exc: BaseException) -> None:
        """标记依赖不可用（日志只打「变化」，不刷屏）。"""
        now = time.monotonic()
        summary = summarize_error(exc)
        self.state.failures += 1
        self.state.last_error = summary
        self.state.last_failure_wall = time.time()

        if self.state.available:
            # 状态迁移：这是唯一一条 WARNING，之后不再重复
            self.state.available = False
            self.state.unavailable_since = now
            # 下一次探针时间 = 从此刻起一个冷却期（见 BreakerState.next_probe_at 说明）
            self.state.next_probe_at = now + self.cooldown()
            self._last_reminder = now
            self.logger.warning(
                "%s，已暂停相关任务（%.0fs 后自动重试；期间不再重复告警）。原因：%s",
                self.unavailable_marker,
                self.cooldown(),
                summary,
            )
            return

        # 已处于不可用：按提醒间隔补报，避免长期静默漏掉故障
        since = self.state.unavailable_since or now
        down_for = now - since
        if self._last_reminder is None or (now - self._last_reminder) >= REMINDER_INTERVAL_S:
            self._last_reminder = now
            self.logger.warning(
                "%s已持续 %.0fs（累计失败 %d 次，跳过 %d 次）。原因：%s",
                self.unavailable_marker,
                down_for,
                self.state.failures,
                self.state.skipped_total,
                summary,
            )
        else:
            self.logger.debug("依赖仍不可用（%s 已 %.0fs）：%s", self.dependency, down_for, summary)

    def reset(self) -> None:
        """重置状态（测试用，或运维手动恢复）。"""
        self.state = BreakerState()
        self._last_reminder = None

    def snapshot(self) -> Dict[str, Any]:
        """导出状态，供 /health 展示。"""
        now = time.monotonic()
        down_for: Optional[float] = None
        retry_in: Optional[float] = None
        if not self.state.available:
            if self.state.unavailable_since is not None:
                down_for = round(now - self.state.unavailable_since, 1)
            if self.state.next_probe_at is not None:
                retry_in = round(max(0.0, self.state.next_probe_at - now), 1)

        return {
            "enabled": self.enabled(),
            "available": self.state.available,
            "failures": self.state.failures,
            "skipped_total": self.state.skipped_total,
            "probes": self.state.probes,
            "last_error": self.state.last_error or None,
            "unavailable_for_s": down_for,
            "next_retry_in_s": retry_in,
            "task_timeout_s": self.timeout(),
            "probe_timeout_s": self.probe_timeout(),
            "cooldown_s": self.cooldown(),
        }

    # ---- 放行判定 ----
    def _should_attempt(self) -> Optional[bool]:
        """本次调用如何处理。

        :return: None = 跳过（熔断中）
                 False = 正常尝试
                 True  = 本次是「探针」尝试（应该用更短的 probe_timeout）

        · 可用 → False
        · 不可用且已到探针时间 → True，并把下次探针推到再一个冷却期后
        · 不可用且未到探针时间 → None

        ★ 两个曾经踩过的坑（都已在真实复现中复现过）：
          1) 放行探针后必须**推迟下一次探针时间**。早期用「距首次失败时间 ≥ 冷却期」
             判定，而首次失败时间从不更新，于是冷却期一过就**每次都放行** ——
             熔断形同虚设，每个 tick 都真连一次依赖（实测 186 次 skip 刷屏）。
          2) 探针必须用**短超时**（见 probe_timeout），否则探针时刻仍会卡住 tick。
        """
        if self.state.available:
            return False

        now = time.monotonic()
        deadline = self.state.next_probe_at
        if deadline is None:  # 防御性：老状态/手工构造时补上
            deadline = now + self.cooldown()
            self.state.next_probe_at = deadline

        if now >= deadline:
            self.state.probes += 1
            # 推迟下一次探针：保证「一个冷却期最多探一次」
            self.state.next_probe_at = now + self.cooldown()
            self.logger.debug(
                "%s 到达探针时刻，放行第 %d 次探针（下次探针 %.0fs 后）",
                self.dependency,
                self.state.probes,
                self.cooldown(),
            )
            return True

        self.state.skipped_total += 1
        self.logger.debug(
            "%s 当前不可用，跳过本次任务（距下次探针 %.0fs）",
            self.dependency,
            max(0.0, deadline - now),
        )
        return None

    # ---- 任务包装 ----
    async def run(
        self,
        op: Callable[[], Awaitable[T]],
        *,
        label: str,
        timeout: Optional[float] = None,
        fallback: Optional[T] = None,
        allow_probe: bool = True,
    ) -> Optional[T]:
        """在「快速失败 + 熔断」保护下执行一个依赖外部资源的任务。

        :param op:       零参可调用对象，调用后返回 awaitable
                         （**延迟创建协程**：被熔断跳过时不会产生 "coroutine never awaited" 警告）
        :param label:    任务名，用于日志定位（如 "tick.match_orders" / "market.write_prices"）
        :param timeout:  硬超时（秒）；None 取配置默认值
        :param fallback: 被跳过或失败时的兜底返回值
        :param allow_probe: **是否允许本调用充当恢复探针**（默认允许）
                           热路径（每 500ms 的 tick）必须传 False：
                           让探针永远不会占用 tick 的预算，
                           恢复检测交给专门的定时探针任务（tasks/health_task.py）。

        行为矩阵：
          · 总开关关闭            → 直接返回 fallback，连状态都不动
          · 熔断中且不许探针      → 直接返回 fallback，零开销
          · 熔断中且到达探针时刻  → 用**短超时**试探一下（见 probe_timeout）
          · 超时 / 连接类异常     → 标记不可用（触发熔断），返回 fallback
          · **非连接类异常**      → 不改熔断状态，**原样上抛**（交由调用方记为真正的错误）
          · 成功                  → 标记可用（若之前不可用则打恢复日志），返回结果

        ⚠️ 不吞 asyncio.CancelledError（它继承 BaseException，不属 Exception）：
           应用关闭时任务必须能正常被取消，否则会卡住关闭流程。
        """
        if not self.enabled():
            self.logger.debug("%s 任务总开关关闭，跳过 %s", self.dependency, label)
            return fallback

        decision = self._should_attempt()
        if decision is None:
            # 熔断中且未到探针时刻 → 零开销跳过
            return fallback
        if decision is True and not allow_probe:
            # 到达探针时刻，但本调用来自热路径（tick）：不允许它当探针。
            # 探针时刻已经被 _should_attempt 推迟了一个冷却期，所以不会反复重试。
            self.logger.debug("%s 到达探针时刻，但 %s 属于热路径，交由专用探针任务处理", self.dependency, label)
            return fallback
        is_probe = bool(decision)

        limit = self.probe_timeout() if is_probe else (self.timeout() if timeout is None else float(timeout))

        started = time.monotonic()
        try:
            result = await asyncio.wait_for(op(), timeout=limit)
        except asyncio.CancelledError:
            raise
        except asyncio.TimeoutError:
            elapsed = time.monotonic() - started
            self.mark_unavailable(
                TimeoutError(
                    f"{label} 超过 {limit:.1f}s 未完成（{self.dependency}无响应"
                    + ("，探针）" if is_probe else "）")
                )
            )
            self.logger.debug("%s 任务 %s 超时被截断（%.2fs，probe=%s）", self.dependency, label, elapsed, is_probe)
            return fallback
        except Exception as exc:  # noqa: BLE001 - 连接异常不应中断主循环
            elapsed = time.monotonic() - started
            if is_connectivity_error(exc):
                self.mark_unavailable(exc)
                self.logger.debug(
                    "%s 任务 %s 连接失败（%.2fs，probe=%s）：%s", self.dependency, label, elapsed, is_probe, exc
                )
                return fallback
            # 非连接类异常 = 业务逻辑/代码缺陷 → 不改熔断状态，原样上抛
            self.logger.error(
                "%s 任务 %s 执行出错（非连接类，不触发熔断，%.2fs）：%s",
                self.dependency,
                label,
                elapsed,
                exc,
                exc_info=True,
            )
            raise

        self.mark_success(reason=label)
        self.logger.debug(
            "%s 任务 %s 成功，耗时 %.3fs（probe=%s）", self.dependency, label, time.monotonic() - started, is_probe
        )
        return result

    async def probe(
        self,
        checker: Callable[[], Awaitable[Any]],
        *,
        label: str,
    ) -> bool:
        """专用恢复探针：在熔断开启时用一个**很便宜的检查**试探依赖是否恢复。

        :param checker: 零参 async 函数；健康时应迅速返回（如 SELECT 1 / PING），
                        失败时抛异常
        :return: 是否检测到已恢复（True 表示熔断已解除）

        与 run() 的区别：
          · run() 走业务逻辑，且要遵守探针冷却；
          · probe() 由定时任务主动调用，**不受冷却期限制**（否则无法主动恢复），
            但仍用短超时，避免拖住调度器。
          · 健康（熔断未开）时直接返回 True，不做任何 IO。
        """
        if self.state.available:
            return True
        if not self.enabled():
            return False

        limit = self.probe_timeout()
        try:
            await asyncio.wait_for(checker(), timeout=limit)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 探针失败是常态，不能抛
            if is_connectivity_error(exc) or isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
                self.mark_unavailable(exc)  # 保持熔断；日志按提醒间隔节流，不会刷屏
                return False
            raise

        self.mark_success(reason=label)
        return True

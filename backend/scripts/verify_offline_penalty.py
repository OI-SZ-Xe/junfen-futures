# 文件路径: backend/scripts/verify_offline_penalty.py
# 用途: **独立验证脚本**（不依赖 pytest）—— 校验「挂机惩罚：离线收益 ×0.1」。
#
# 为什么是独立脚本而不是只写 pytest 用例
# ------------------------------------------------------------------
#   本项目当前的约定：本轮**不跑 pytest**（用户要求），
#   改用「独立脚本 + 静态/AST 校验 + 真实入账 + 源码接线」。
#   因此本脚本自带一段**真实数据库流程**（内存 SQLite 跑真实的
#   distribute_dividend），并用**退出码**给结论（0 = 全过，1 = 有失败），
#   任何 CI 都能直接消费。
#
# 用法（在 backend/ 目录下）
# ------------------------------------------------------------------
#   ..\.venv\Scripts\python.exe scripts\verify_offline_penalty.py
#   # 或
#   python -m scripts.verify_offline_penalty
#
# 验什么（五段）
# ------------------------------------------------------------------
#   A 规则：阈值 60 / 倍数 0.1 / 文案可读 / 关闭态（multiplier=1.0）
#   B 判定：在线、断线 30s、断线 61s、临界、**未知用户 fail-open**、多端
#   C 打折：量化到 4 位小数、1 倍不变值、Decimal 无 float 尾巴
#   D ★ 真实入账（内存 SQLite + 真实 distribute_dividend）：
#        在线全额 / 离线 1/10 / 重连恢复 / **资金池恒等式** / 审计字段 / 注入倍数
#   E 源码接线：配置项、服务调用点、审计键、任务日志、接口下发（AST + 剥注释）

from __future__ import annotations

import ast
import asyncio
import re
import sys
import time
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

# ---- 控制台强制 UTF-8：Windows 默认 GBK 会在打印中文时崩掉，
#      那会让脚本“一条断言都没跑就挂了”，看起来像产品坏了。----
try:  # pragma: no cover
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
except Exception:  # pragma: no cover
    pass

BACKEND_ROOT = Path(__file__).resolve().parents[1]
for _candidate in (BACKEND_ROOT, Path.cwd()):
    if (_candidate / "app").is_dir() and str(_candidate) not in sys.path:
        sys.path.insert(0, str(_candidate))

try:
    from app.core.config import get_settings, reset_settings_cache
    from app.services.offline_income import (
        OFFLINE_FACTOR_ONLINE,
        apply_offline_factor,
        is_offline_penalized,
        offline_income_factor,
        offline_penalty_rule,
    )
    from app.ws.manager import _Presence, manager
except ModuleNotFoundError as exc:  # pragma: no cover
    print(
        "\n❌ 找不到 app 包（请在 backend/ 目录下执行，或用 "
        "`python -m scripts.verify_offline_penalty`）\n"
        f"   当前工作目录：{Path.cwd()}\n"
        f"   原始错误    ：{exc}\n",
        file=sys.stderr,
    )
    raise SystemExit(2)

PROJECT_ROOT = BACKEND_ROOT.parent


# ===========================================================================
# 迷你测试运行器（与项目既有 verify 脚本同风格）
# ===========================================================================
class Runner:
    def __init__(self) -> None:
        self.passed = 0
        self.failed: List[Tuple[str, str]] = []

    def check(self, label: str, condition: bool, detail: str = "") -> bool:
        if condition:
            self.passed += 1
            print(f"  ✅ {label}")
        else:
            self.failed.append((label, detail))
            print(f"  ❌ {label}" + (f"  ← {detail}" if detail else ""))
        return bool(condition)

    def eq(self, label: str, actual: Any, expected: Any) -> bool:
        return self.check(label, actual == expected, f"实际 {actual!r} ≠ 期望 {expected!r}")

    def section(self, title: str) -> None:
        print(f"\n{'=' * 78}\n{title}\n{'=' * 78}")


R = Runner()


# ===========================================================================
# A 规则
# ===========================================================================
def section_a() -> None:
    R.section("A · 规则（阈值 / 倍数 / 文案 / 关闭态）")
    rule = offline_penalty_rule()
    print(f"  当前规则：{rule}")
    R.eq("A1 阈值 = 60 秒（不是 frozen 的 30）", rule["threshold_s"], 60)
    R.check("A2 倍数 = 0.1", abs(rule["multiplier"] - 0.1) < 1e-12, str(rule["multiplier"]))
    R.check("A3 enabled = True", rule["enabled"] is True)
    R.check("A4 文案含阈值 60", "60" in rule["description"], rule["description"])
    R.check("A5 文案含 1/10（比 0.1 倍更易读）", "1/10" in rule["description"], rule["description"])
    R.check("A6 文案含「分红」", "分红" in rule["description"], rule["description"])

    # 关闭态：multiplier = 1.0
    settings = get_settings()
    original = settings.OFFLINE_INCOME_MULTIPLIER
    try:
        settings.OFFLINE_INCOME_MULTIPLIER = 1.0
        off = offline_penalty_rule()
        R.check("A7 multiplier=1.0 → enabled=False", off["enabled"] is False)
        R.check("A8 关闭态文案说明「已关闭」", "关闭" in off["description"], off["description"])
    finally:
        settings.OFFLINE_INCOME_MULTIPLIER = original
        reset_settings_cache()
    R.check("A9 恢复默认设置后倍数回到 0.1", abs(offline_penalty_rule()["multiplier"] - 0.1) < 1e-12)


# ===========================================================================
# B 判定
# ===========================================================================
def _offline(uid: int, seconds_ago: float) -> None:
    manager._presence[int(uid)] = _Presence(
        connections=0, last_offline_at=time.monotonic() - float(seconds_ago)
    )


def _online(uid: int) -> None:
    manager._presence[int(uid)] = _Presence(connections=1, last_offline_at=None)


def section_b() -> None:
    R.section("B · 在线 / 离线判定（含失败方向）")
    saved = dict(manager._presence)
    manager._presence.clear()
    try:
        _online(9001)
        R.check("B1 在线 → 不打折", is_offline_penalized(9001) is False)
        R.eq("B2 在线倍数 = 1", offline_income_factor(9001), OFFLINE_FACTOR_ONLINE)

        _offline(9002, 30)
        R.check("B3 断线 30s（<60）→ 不打折", is_offline_penalized(9002) is False)
        R.eq("B4 断线 30s 倍数 = 1", offline_income_factor(9002), OFFLINE_FACTOR_ONLINE)

        _offline(9003, 61)
        R.check("B5 断线 61s（≥60）→ 打折", is_offline_penalized(9003) is True)
        R.eq("B6 断线 61s 倍数 = 0.1", offline_income_factor(9003), Decimal("0.1"))

        _offline(9004, 59.9)
        R.check("B7 临界 59.9s → 不打折", is_offline_penalized(9004) is False)
        _offline(9005, 60.5)
        R.check("B8 临界 60.5s → 打折", is_offline_penalized(9005) is True)

        # ★★ fail-open：本进程没见过的人（模拟「后端刚重启」）
        R.check(
            "B9 未知用户（重启后 / 从未连接）→ **按在线处理**（fail-open）",
            is_offline_penalized(987654) is False,
            "若这条变红，说明有人把「未知」改成了「离线」——一次部署会罚全体玩家",
        )
        R.eq("B10 未知用户倍数 = 1", offline_income_factor(987654), OFFLINE_FACTOR_ONLINE)

        # ★ 反证：`not is_online` 这种写法是错的（对未知用户给出相反结论）
        from app.ws.manager import manager as mgr

        R.check(
            "B11 反证：未知用户上 `not is_online()` 与正确判定**结论相反**",
            (not mgr.is_online(987654)) is True and is_offline_penalized(987654) is False,
            "两者必须相反，才能证明我们用的是 is_offline_longer_than 而不是 not is_online",
        )

        # 多端：还有一条连接
        manager._presence[9006] = _Presence(connections=2, last_offline_at=None)
        R.check("B12 多端在线 → 不打折", is_offline_penalized(9006) is False)
        manager._presence[9006].connections = 1
        R.check("B13 掉一条还剩一条 → 仍不打折", is_offline_penalized(9006) is False)
        manager._presence[9006].connections = 0
        manager._presence[9006].last_offline_at = time.monotonic() - 120
        R.check("B14 全部掉线 120s → 打折", is_offline_penalized(9006) is True)
    finally:
        manager._presence.clear()
        manager._presence.update(saved)


# ===========================================================================
# C 打折计算
# ===========================================================================
def section_c() -> None:
    R.section("C · 打折计算（量化与 Decimal 干净度）")
    R.eq("C1 500 × 0.1 = 50.0000", apply_offline_factor(Decimal("500"), Decimal("0.1")), Decimal("50.0000"))
    R.eq(
        "C2 138.80 × 0.1 = 13.8800（不出现 float 尾巴）",
        apply_offline_factor(Decimal("138.80"), Decimal("0.1")),
        Decimal("13.8800"),
    )
    R.eq(
        "C3 1 倍不改变数值（含 4 位小数）",
        apply_offline_factor(Decimal("123.4567"), OFFLINE_FACTOR_ONLINE),
        Decimal("123.4567"),
    )
    R.eq("C4 0 倍 → 0.0000", apply_offline_factor(Decimal("88.88"), Decimal("0")), Decimal("0.0000"))
    R.eq(
        "C5 0.25 倍 → 精确四分之一",
        apply_offline_factor(Decimal("100"), Decimal("0.25")),
        Decimal("25.0000"),
    )


# ===========================================================================
# D ★ 真实入账（内存 SQLite + 真实 distribute_dividend）
# ===========================================================================
def _tables():
    """与 conftest 相同的最小表集合（顺序由 SQLAlchemy 按外键自动排序）。"""
    from app.core.sqlite_compat import register_sqlite_type_hooks
    from app.models.achievement import Achievement, UserAchievement
    from app.models.audit import AuditLog
    from app.models.channel import Channel, ChannelAccount, ChannelMember
    from app.models.director_application import DirectorApplication
    from app.models.director_log import DirectorLog
    from app.models.loan import Loan
    from app.models.news import News
    from app.models.order import Order
    from app.models.position import Position
    from app.models.rooftop import RooftopRecord
    from app.models.settlement import Settlement
    from app.models.trade import Trade
    from app.models.user import User

    register_sqlite_type_hooks()
    return [
        User.__table__, Order.__table__, Trade.__table__, Position.__table__,
        Settlement.__table__, Loan.__table__, RooftopRecord.__table__,
        Achievement.__table__, UserAchievement.__table__, AuditLog.__table__,
        DirectorLog.__table__, Channel.__table__, ChannelMember.__table__,
        ChannelAccount.__table__, News.__table__, DirectorApplication.__table__,
    ]


async def _new_session():
    """新建一个内存 SQLite + 一个会话。"""
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
    from sqlalchemy.pool import StaticPool

    engine = create_async_engine(
        "sqlite+aiosqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
        future=True,
    )
    async with engine.begin() as conn:
        tables = _tables()
        await conn.run_sync(lambda sc: __import__("app.core.database", fromlist=["Base"]).Base.metadata.create_all(sc, tables=tables))
    maker = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False, autoflush=False)
    return engine, maker()


async def _holder(session, username: str, *, symbol: str = "CLS1",
                  quantity: str = "10", entry: str = "5", balance: str = "100000"):
    """造持有者：一个用户 + 一笔未平仓多头持仓（分红只发给多头持有者）。"""
    from app.models.base import PositionSide, PositionStatus
    from app.models.position import Position
    from app.models.user import User

    user = User(username=username, password_hash="x", balance=Decimal(balance))
    session.add(user)
    await session.flush()
    session.add(
        Position(
            user_id=user.id, symbol=symbol, side=PositionSide.LONG,
            quantity=Decimal(quantity), entry_price=Decimal(entry), leverage=1,
            margin=Decimal("100"), status=PositionStatus.OPEN,
        )
    )
    await session.flush()
    return user


async def _balance(session, user_id: int) -> Decimal:
    from app.models.user import User
    from app.services.position import money

    await session.flush()
    row = await session.get(User, int(user_id))
    return money(row.balance)


async def _scenario_online() -> Tuple[bool, str]:
    """在线玩家 → 全额。"""
    from app.services.dividend import distribute_dividend
    from app.services.position import clear_price_cache

    clear_price_cache()
    engine, session = await _new_session()
    try:
        user = await _holder(session, "sc_online")
        _online(user.id)
        expect = _raw_dividend("CLS1", "10")
        before = await _balance(session, user.id)
        result = await distribute_dividend(session, scope="class", now=1_700_000_000_000)
        after = await _balance(session, user.id)
        ok = (
            result.recipients[user.id] == expect
            and result.offline_discounts == {}
            and (after - before) == expect
        )
        return ok, (
            f"现价 {_price_of('CLS1')} → 理论 {expect}；实发 {result.recipients[user.id]}，"
            f"余额变化 {after - before}"
        )
    finally:
        await session.close()
        await engine.dispose()


async def _scenario_offline() -> Tuple[bool, str]:
    """离线玩家 → 十分之一。"""
    from app.services.dividend import distribute_dividend
    from app.services.position import clear_price_cache

    clear_price_cache()
    engine, session = await _new_session()
    try:
        user = await _holder(session, "sc_offline")
        _offline(user.id, 300)
        raw = _raw_dividend("CLS1", "10")
        expect = _offline_expected("CLS1", "10")
        forgone = raw - expect
        before = await _balance(session, user.id)
        result = await distribute_dividend(session, scope="class", now=1_700_000_000_000)
        after = await _balance(session, user.id)
        ok = (
            result.recipients[user.id] == expect
            and result.offline_discounts[user.id] == forgone
            and result.total_dividend == expect
            and (after - before) == expect
        )
        return ok, (
            f"理论 {raw} → 实发 {result.recipients[user.id]}（期望 {expect}），"
            f"少发 {result.offline_discounts[user.id]}，余额变化 {after - before}"
        )
    finally:
        await session.close()
        await engine.dispose()


async def _scenario_boundary() -> Tuple[bool, str]:
    """边界：刚断线 5 秒 → 全额；超过阈值 → 打折。"""
    from app.services.dividend import distribute_dividend
    from app.services.position import clear_price_cache

    clear_price_cache()
    engine, session = await _new_session()
    try:
        user = await _holder(session, "sc_boundary")
        raw = _raw_dividend("CLS1", "10")
        low = _offline_expected("CLS1", "10")
        _offline(user.id, 5)  # 刚断线
        first = await distribute_dividend(session, scope="class", now=1_700_000_000_000)
        just_ok = first.recipients[user.id] == raw and first.offline_discounts == {}

        _offline(user.id, 61)  # 超过阈值
        second = await distribute_dividend(session, scope="class", now=1_700_000_300_000)
        over_ok = second.recipients[user.id] == low

        _online(user.id)  # 重连
        third = await distribute_dividend(session, scope="class", now=1_700_000_600_000)
        back_ok = third.recipients[user.id] == raw

        return (just_ok and over_ok and back_ok), (
            f"刚断线 {first.recipients[user.id]}（期望 {raw}）/ 超阈值 {second.recipients[user.id]}"
            f"（期望 {low}）/ 重连后 {third.recipients[user.id]}（期望 {raw}）"
        )
    finally:
        await session.close()
        await engine.dispose()


async def _scenario_pool_identity() -> Tuple[bool, str]:
    """★★ 打折后资金池恒等式仍成立（Σ扣款 + 系统补 = 实发总额）。"""
    from app.models.base import PositionSide, PositionStatus
    from app.models.position import Position
    from app.models.user import User
    from app.services.dividend import distribute_dividend
    from app.services.position import clear_price_cache, money

    clear_price_cache()
    engine, session = await _new_session()
    try:
        holder = await _holder(session, "pool_holder")
        _offline(holder.id, 300)  # 持有者离线 → 总额只有 1/10

        # 巨亏者：持仓成本极高 → 亏损池足够覆盖分红（否则走「系统补」分支）
        loser = User(username="pool_loser", password_hash="x", balance=Decimal("100000"))
        session.add(loser)
        await session.flush()
        session.add(
            Position(
                user_id=loser.id, symbol="MAT", side=PositionSide.LONG,
                quantity=Decimal("10"), entry_price=Decimal("99999"), leverage=1,
                margin=Decimal("100"), status=PositionStatus.OPEN,
            )
        )
        await session.flush()

        before_loser = await _balance(session, loser.id)
        result = await distribute_dividend(session, scope="class", now=1_700_000_000_000)
        plan = result.plan

        # 恒等式 A：Σ扣款 + 系统补 == **实发总额**（result.total_dividend）
        identity_plan = money(plan.deducted_total + plan.system_covered) == money(result.total_dividend)
        # ★★ 恒等式 B（真正能拦住“钱凭空消失”的那一条）：
        #   Σ扣款 + 系统补 == **Σ实际打给每个人的钱**（result.recipients）。
        #   ⚠️ 为什么必须有 B：如果打折做在「算出 total 之后」，
        #      total_dividend 与 plan 仍然是自洽的（两边同源），恒等式 A **照样绿**；
        #      但实际发放的 recipients 已经被缩小了 —— 钱从亏损者兜里出去、没人收到。
        #      本脚本第一版只有 A，注入验证（把打折挪到求和之后）当场证明 A 拦不住。
        paid_total = money(sum(result.recipients.values(), Decimal("0")))
        identity_paid = money(plan.deducted_total + plan.system_covered) == paid_total
        no_overcharge = money(plan.deducted_total) <= money(result.total_dividend)
        discounted = result.total_dividend == _offline_expected("CLS1", "10")
        return (identity_plan and identity_paid and no_overcharge and discounted), (
            f"总额 {result.total_dividend} / Σ扣款 {plan.deducted_total} / 系统补 {plan.system_covered} "
            f"/ Σ实发 {paid_total} / 恒等式A {'成立' if identity_plan else '不成立'}，"
            f"恒等式B {'成立' if identity_paid else '不成立'}（巨亏者余额 {before_loser}）"
        )
    finally:
        await session.close()
        await engine.dispose()


async def _scenario_audit() -> Tuple[bool, str]:
    """审计日志：received=实发、offline_discounted=True、offline_forgone=差额。"""
    from sqlalchemy import select

    from app.models.audit import AuditLog
    from app.services.dividend import distribute_dividend
    from app.services.position import clear_price_cache

    clear_price_cache()
    engine, session = await _new_session()
    try:
        user = await _holder(session, "audit_user")
        _offline(user.id, 300)
        await distribute_dividend(session, scope="class", now=1_700_000_000_000)
        await session.flush()
        rows = list(
            (
                await session.execute(
                    select(AuditLog).where(
                        AuditLog.user_id == user.id, AuditLog.action == "dividend"
                    )
                )
            ).scalars().all()
        )
        detail = rows[-1].detail if rows else {}
        raw = _raw_dividend("CLS1", "10")
        expect = _offline_expected("CLS1", "10")
        ok = (
            bool(rows)
            and abs(Decimal(str(detail.get("received", -1))) - expect) < Decimal("0.0001")
            and detail.get("offline_discounted") is True
            and abs(Decimal(str(detail.get("offline_forgone", -1))) - (raw - expect)) < Decimal("0.0001")
            # 对账公式：实发 + 少发 = 理论应收
            and abs(
                Decimal(str(detail.get("received", 0)))
                + Decimal(str(detail.get("offline_forgone", 0)))
                - raw
            ) < Decimal("0.0001")
        )
        return ok, f"理论 {raw}；detail = {detail}"
    finally:
        await session.close()
        await engine.dispose()


async def _scenario_injected() -> Tuple[bool, str]:
    """注入倍数（折扣逻辑与在线状态解耦）。"""
    from app.services.dividend import distribute_dividend
    from app.services.position import clear_price_cache, money

    clear_price_cache()
    engine, session = await _new_session()
    try:
        user = await _holder(session, "inject_user")
        _online(user.id)  # 在线，但注入 0.5
        raw = _raw_dividend("CLS1", "10")
        expect = money(raw * Decimal("0.5"))
        result = await distribute_dividend(
            session, scope="class", now=1_700_000_000_000,
            factor_for=lambda _uid: Decimal("0.5"),
        )
        ok = result.recipients[user.id] == expect
        return ok, f"理论 {raw} → 实发 {result.recipients[user.id]}（期望 {expect}）"
    finally:
        await session.close()
        await engine.dispose()


async def _scenario_pe_scope() -> Tuple[bool, str]:
    """体育（PE）走同一个逻辑：离线也 ×0.1。"""
    from app.services.dividend import distribute_dividend
    from app.services.position import clear_price_cache

    clear_price_cache()
    engine, session = await _new_session()
    try:
        user = await _holder(session, "pe_user", symbol="PE")
        _offline(user.id, 300)
        expect = _offline_expected("PE", "10")
        result = await distribute_dividend(session, scope="pe", now=1_700_000_000_000)
        # PE：10 手 × 现价 × 1%，离线再 ×0.1
        ok = result.recipients[user.id] == expect
        return ok, (
            f"现价 {_price_of('PE')} → 理论 {_raw_dividend('PE', '10')}；"
            f"实发 {result.recipients.get(user.id)}（期望 {expect}）"
        )
    finally:
        await session.close()
        await engine.dispose()


async def _scenario_subject_no_dividend() -> Tuple[bool, str]:
    """科目（不吃分红）不受影响：数学持仓不派息，也不会有折扣记录。"""
    from app.services.dividend import distribute_dividend
    from app.services.position import clear_price_cache

    clear_price_cache()
    engine, session = await _new_session()
    try:
        user = await _holder(session, "mat_user", symbol="MAT")
        _offline(user.id, 300)
        before = await _balance(session, user.id)
        result = await distribute_dividend(session, scope="class", now=1_700_000_000_000)
        after = await _balance(session, user.id)
        ok = (
            user.id not in result.recipients
            and result.offline_discounts == {}
            and (after - before) == Decimal("0")
        )
        return ok, f"收款人 {list(result.recipients)}，余额变化 {after - before}"
    finally:
        await session.close()
        await engine.dispose()


def section_d() -> None:
    R.section("D · 真实入账（内存 SQLite + 真实 distribute_dividend）")
    scenarios: List[Tuple[str, Callable[[], Any]]] = [
        ("D1 在线玩家 → 全额", _scenario_online),
        ("D2 离线玩家 → 十分之一（少发额被记录）", _scenario_offline),
        ("D3 边界：刚断线全额 / 超阈值打折 / 重连恢复", _scenario_boundary),
        ("D4 ★★ 打折后资金池恒等式仍成立（含「钱没凭空消失」）", _scenario_pool_identity),
        ("D5 审计日志：received=实发、offline_forgone=差额", _scenario_audit),
        ("D6 注入倍数（折扣逻辑与在线状态解耦）", _scenario_injected),
        ("D7 体育（PE，10 分钟周期）同样打折", _scenario_pe_scope),
        ("D8 科目（数学）不派息 → 无折扣记录、余额不变", _scenario_subject_no_dividend),
    ]
    for label, factory in scenarios:
        try:
            ok, detail = asyncio.run(factory())
        except Exception as exc:  # noqa: BLE001
            R.check(label, False, f"抛出异常 {type(exc).__name__}: {exc}")
            continue
        R.check(label, ok, detail)


# ===========================================================================
# E 源码接线（AST + 剥注释文本）
# ===========================================================================
def _read(rel: str) -> str:
    path = PROJECT_ROOT / rel
    if not path.exists():
        return ""
    return path.read_text(encoding="utf-8")


def _strip_comments(text: str) -> str:
    """剥掉行注释与块注释（保留行数）。

    ★ 为什么必须先剥注释（本项目反复踩到）：
      说明“为什么这么写”的注释里**必然要引用**那段代码（例如
      「不要写成 not is_online(...)」），不剥的话断言会被注释误命中 —— 得到假绿。
    """
    out_lines: List[str] = []
    in_block = False
    for line in text.split("\n"):
        if in_block:
            if "*/" in line:
                in_block = False
                line = line.split("*/", 1)[1]
            else:
                out_lines.append("")
                continue
        if "/*" in line:
            in_block = True
            line = line.split("/*", 1)[0]
        # 行注释：# 前面若在字符串里（本项目极少）不做处理；这里按整行剥离
        idx = line.find("#")
        if idx >= 0:
            line = line[:idx]
        out_lines.append(line)
    return "\n".join(out_lines)


def _calls_in(text: str, func_name: str) -> int:
    """AST 统计某函数被调用的次数（比字符串匹配更抗排版）。"""
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return -1
    count = 0
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            fn = node.func
            name = getattr(fn, "id", None) or getattr(fn, "attr", None)
            if name == func_name:
                count += 1
    return count


def _uses_not_is_online(text: str) -> bool:
    """AST 检测「是否把 `not x.is_online(...)` 当成离线判定」。

    ★★ 为什么这里**必须**用 AST，而不能用文本/正则：
      本项目的 Python 文件里，解释取舍的**文档字符串里必然写着**
      「不要写成 `not is_online(...)`」（这一句话就是在解释为什么不那么写）。
      文本检查（哪怕剥了 `#` 注释）依然会命中 docstring —— 得到**假红**，
      然后开发者只能二选一：删掉解释，或者关掉这条检查。
      （这正是 docs/09 附录 B 坑 2 的同一个陷阱，只是这次换成了 docstring。）
    """
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return True  # 解析失败时按“有嫌疑”处理（宁可吵，不要漏）
    for node in ast.walk(tree):
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            for sub in ast.walk(node.operand):
                if isinstance(sub, ast.Attribute) and sub.attr == "is_online":
                    return True
    return False


def _attribute_names(text: str) -> List[str]:
    """AST 列出代码里访问过的所有属性名（用于“真的调了它”类断言）。"""
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return []
    return [
        node.attr
        for node in ast.walk(tree)
        if isinstance(node, ast.Attribute)
    ]


# ---------------------------------------------------------------- 金额推导
# 【为什么不把「应该是 2.5」写死】
#   分红的金额 = 持仓市值 × 分红比例，而市值取的是**当前价**
#   （services/dividend.position_market_value）。把金额写死会与行情/符号配置
#   耦合：本脚本第一版就因为假设「CLS1 现价 = 5」而 5 条全红 ——
#   而实际上**被验证的逻辑完全正确**（离线确实是 1/10）。
#   因此这里改为「按规则推导期望值」（市值 × 比例），只把**折扣**当被验证对象。
def _raw_dividend(symbol: str, quantity: str) -> Decimal:
    """理论应收分红（未打折）= 市值 × 比例，与现有实现同一口径。"""
    from app.services.dividend import dividend_rate, position_market_value
    from app.services.position import money

    value = position_market_value(symbol, Decimal(quantity))
    return money(value * dividend_rate(symbol))


def _offline_expected(symbol: str, quantity: str = "10") -> Decimal:
    """离线应收 = 理论应收 × 0.1（量化到 4 位）。"""
    from app.services.position import money

    return money(_raw_dividend(symbol, quantity) * Decimal("0.1"))


def _price_of(symbol: str) -> Decimal:
    from app.services.market import get_current_price
    from app.services.position import money

    return money(get_current_price(symbol))


def section_e() -> None:
    R.section("E · 源码接线（配置 / 调用点 / 审计键 / 日志 / 接口下发）")

    cfg = _read("backend/app/core/config.py")
    R.check("E1 config 有 OFFLINE_INCOME_THRESHOLD_S（默认 60）",
            bool(re.search(r"OFFLINE_INCOME_THRESHOLD_S:\s*int\s*=\s*Field\(default=60", cfg)),
            "配置项缺失或默认值不是 60")
    R.check("E2 config 有 OFFLINE_INCOME_MULTIPLIER（默认 0.1）",
            bool(re.search(r"OFFLINE_INCOME_MULTIPLIER:\s*float\s*=\s*Field\(default=0\.1", cfg)))

    oi = _read("backend/app/services/offline_income.py")
    R.check("E3 离线判定走 is_offline_longer_than（AST 确认真的调了它）",
            "is_offline_longer_than" in _attribute_names(oi))
    R.check("E4 且代码里**没有**把 `not is_online(...)` 当离线用（AST，不误伤 docstring）",
            _uses_not_is_online(oi) is False,
            "若变红：有人把「未知」当成了「离线」——重启后会罚全体玩家")

    div = _read("backend/app/services/dividend.py")
    R.check("E5 分红服务引用了 offline_income 的因子函数",
            "offline_income_factor" in div and "apply_offline_factor" in div)
    stripped_div = _strip_comments(div)
    R.check("E6 打折发生在**求和之前**（total_dividend 的赋值在打折循环之后）",
            stripped_div.find("offline_income_factor if factor_for is None") <
            stripped_div.find('total_dividend = money(sum(recipients.values()'),
            "顺序反了会导致「少发但不减扣」——钱凭空消失")
    R.check("E7 审计 detail 写了 offline_discounted / offline_forgone",
            '"offline_discounted"' in stripped_div and '"offline_forgone"' in stripped_div)
    R.check("E8 结果对象带 offline_discounts（供任务日志用）",
            "offline_discounts" in stripped_div)

    task = _strip_comments(_read("backend/app/tasks/dividend_task.py"))
    R.check("E9 分红任务打了「离线，分红 X → Y」日志",
            "离线，分红" in task and "_log_offline_penalties" in task,
            "玩家离线时是静默扣减，没有日志就永远查不出原因")
    R.check("E10 日志函数在整个文件里被调用（不是定义了没人用）",
            _calls_in(task, "_log_offline_penalties") >= 1)

    schema = _strip_comments(_read("backend/app/schemas/dividend.py"))
    R.check("E11 响应模型下发了 offline_penalty（阈值/倍数/文案）",
            "OfflinePenaltyOut" in schema
            and all(k in schema for k in ("threshold_s", "multiplier", "enabled", "description")))

    api = _strip_comments(_read("backend/app/api/dividend.py"))
    R.check("E12 接口把规则填进响应（单一真源 offline_penalty_rule）",
            "offline_penalty_rule" in api and "OfflinePenaltyOut(" in api)

    # ★ 单一真源：别处不许再写 0.1 这个魔数（允许出现在 config 默认值与文案里）
    others = [
        ("backend/app/services/dividend.py", div),
        ("backend/app/tasks/dividend_task.py", _read("backend/app/tasks/dividend_task.py")),
    ]
    offenders = [
        name for name, text in others
        if re.search(r"0\.1\s*\*|=\s*0\.1\b|Decimal\(\"0\.1\"\)", _strip_comments(text))
    ]
    R.check("E13 打折倍数是配置驱动，没有在别处写死 0.1（避免两套口径）",
            not offenders, f"疑似硬编码：{offenders}")

    # 前端：面板要展示规则文案（否则机制对玩家不可见）
    panel = _read("frontend/src/components/Dividend/DividendPanel.vue")
    R.check("E14 前端分红面板展示了 offline_penalty.description",
            "offline_penalty" in panel and "description" in panel)
    ts = _read("frontend/src/api/dividend.ts")
    R.check("E15 前端类型里有 OfflinePenalty 接口",
            "OfflinePenalty" in ts and "threshold_s" in ts and "multiplier" in ts)


# ===========================================================================
# 主流程
# ===========================================================================
def main() -> int:
    print("挂机惩罚（离线收益 ×0.1）· 独立验证")
    print(f"项目根：{PROJECT_ROOT}")
    section_a()
    section_b()
    section_c()
    section_d()
    section_e()

    total = R.passed + len(R.failed)
    print(f"\n{'=' * 78}")
    if R.failed:
        print(f"❌ 结论：{R.passed}/{total} 项通过，{len(R.failed)} 项失败")
        for label, detail in R.failed:
            print(f"   · {label}" + (f"  ← {detail}" if detail else ""))
        return 1
    print(f"✅ 结论：{R.passed}/{total} 项全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

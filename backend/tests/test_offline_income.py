# 文件路径: backend/tests/test_offline_income.py
# 用途: 挂机惩罚（离线收益 ×0.1）测试 —— 判定规则 + 分红打折的真实入账。
#
# 覆盖的需求（用户 2026-10-12）
# ------------------------------------------------------------------
#   · 在线玩家分红正常
#   · 离线玩家分红 ×0.1
#   · 边界：分红**那一刻**刚断线 / 已断线超过阈值
#   · 资金池恒等式在打折后仍成立（这条不在需求里，但不测就会悄悄坏）
#   · fail-open：本进程没见过的人（重启后 / 从没连过）**必须按在线处理**
#
# 【本文件为什么直接摆弄 manager._presence】
#   在线判定的真实数据源就是 ws/manager 的 `_presence`（进程内存）。
#   这里**不改生产代码**去迁就测试，而是构造与生产完全同形的状态
#   （`_Presence(connections=..., last_offline_at=...)`），
#   因为 `is_offline_longer_than` 读的就是这两个字段。
#   另有一条用例走 `factor_for` 注入，证明「打折这件事本身」与在线状态解耦
#   （这样即使将来换成 Redis 在线状态，打折逻辑的测试也不用重写）。
#
# ⚠️ 贷款利息的 ×0.1 **不在本文件**：它与现有「利息重算而非累加」模型冲突
#    （在任务里乘 0.1 会被 repay() 覆盖，属于空转）。详见交付说明与 docs/08 A213。

from __future__ import annotations

import time
from decimal import Decimal

import pytest

from app.core.config import get_settings
from app.models.audit import AuditLog
from app.models.base import PositionSide, PositionStatus
from app.models.position import Position
from app.models.user import User
from app.services.offline_income import (
    OFFLINE_FACTOR_ONLINE,
    apply_offline_factor,
    is_offline_penalized,
    offline_income_factor,
    offline_penalty_rule,
)
from app.services.position import money
from app.ws.manager import _Presence, manager

PASSWORD = "TestPass123!"


# ===========================================================================
# 夹具
# ===========================================================================
@pytest.fixture(autouse=True)
def _isolate_presence():
    """每个用例前后都清空在线状态，避免用例之间互相污染。

    ★ 为什么必须清：`_presence` 是**进程级单例**。
      上一个用例留下的「用户 9003 离线 61 秒」在下一个用例里依然生效，
      会让「在线 → 全额」那条用例随机变红（而且看起来像产品 bug）。
    """
    saved = dict(manager._presence)
    manager._presence.clear()
    yield
    manager._presence.clear()
    manager._presence.update(saved)


def _mark_offline(user_id: int, seconds_ago: float) -> None:
    """把一个用户标记成「已断线 seconds_ago 秒」（与生产同形的状态）。"""
    manager._presence[int(user_id)] = _Presence(
        connections=0,
        last_offline_at=time.monotonic() - float(seconds_ago),
    )


def _mark_online(user_id: int) -> None:
    """把一个用户标记成在线（有连接）。"""
    manager._presence[int(user_id)] = _Presence(connections=1, last_offline_at=None)


# ===========================================================================
# 组 1：规则本身（阈值 / 倍数 / 文案）
# ===========================================================================
class TestPenaltyRule:
    """验证目标：阈值 60 秒、倍数 0.1，且界面文案由后端产出。"""

    def test_rule_defaults(self):
        """默认规则：60 秒 / 0.1 倍 / 生效。"""
        rule = offline_penalty_rule()
        assert rule["threshold_s"] == 60, "离线阈值必须是 60 秒（不是 frozen 的 30）"
        assert rule["multiplier"] == pytest.approx(0.1)
        assert rule["enabled"] is True

    def test_rule_description_is_human_readable(self):
        """★ 文案必须能独立读懂（前端直接展示，不自己拼数字）。"""
        description = offline_penalty_rule()["description"]
        assert "60" in description, "文案里必须写明阈值（否则玩家不知道多少秒算离线）"
        assert "1/10" in description, "0.1 要显示成 1/10（比“0.1 倍”更易读）"
        assert "分红" in description

    def test_disabled_when_multiplier_is_one(self, monkeypatch):
        """倍数填 1.0 = 关闭惩罚：enabled 为 False 且文案说明已关闭。"""
        from app.core import config as config_module

        settings = get_settings()
        monkeypatch.setattr(settings, "OFFLINE_INCOME_MULTIPLIER", 1.0)
        rule = offline_penalty_rule()
        assert rule["enabled"] is False
        assert "关闭" in rule["description"]
        # ★★ 【2026-10-16 修正】这里原来有一句 `reset_settings_cache()`，**已删除**。
        #
        # 为什么删（它直接造成 test_seed_data 的 4 个用例失败）：
        #   · 它写在**断言之后** —— 对本用例的结果没有任何影响（改不了已发生的断言）；
        #   · 而它把**全局配置缓存**清掉了，于是之后任何一次 `get_settings()`
        #     都会新建另一个 Settings 实例；test_seed_data 用的是导入期快照，
        #     补丁从此全部失效（报错是“期望 fallback_director、实际 superdirector”）。
        #   · 实测：单跑本文件 17 passed；一旦把它排在 test_seed_data 之前就 4 failed。
        # ⇒ 这正好是 **docs/08 A31** 裁定过的那件事：“测试里不能随便用 reset_settings_cache()”。
        # 本用例需要「改配置」时只要 monkeypatch 单例属性即可（monkeypatch 会在收尾自动还原）。
        assert config_module is not None

    def test_apply_factor_quantizes_like_money(self):
        """打折走 money() 量化（4 位小数），不引入 float 尾巴。"""
        assert apply_offline_factor(Decimal("500"), Decimal("0.1")) == Decimal("50.0000")
        assert str(apply_offline_factor(Decimal("138.80"), Decimal("0.1"))) == "13.8800"
        # 1 倍必须原样返回（不许因为量化而改变数值）
        assert apply_offline_factor(Decimal("123.4567"), OFFLINE_FACTOR_ONLINE) == Decimal("123.4567")


# ===========================================================================
# 组 2：在线 / 离线判定（含失败方向）
# ===========================================================================
class TestOfflineJudgement:
    """验证目标：阈值边界与 fail-open（绝不能误罚全体）。"""

    def test_online_factor_is_one(self):
        """在线 → 全额。"""
        _mark_online(9101)
        assert is_offline_penalized(9101) is False
        assert offline_income_factor(9101) == OFFLINE_FACTOR_ONLINE

    def test_offline_under_threshold_is_full(self):
        """断线 30 秒（< 60）→ 仍算在线（规则是“超过 60 秒”）。"""
        _mark_offline(9102, 30)
        assert is_offline_penalized(9102) is False
        assert offline_income_factor(9102) == OFFLINE_FACTOR_ONLINE

    def test_offline_over_threshold_is_discounted(self):
        """断线 61 秒（≥ 60）→ ×0.1。"""
        _mark_offline(9103, 61)
        assert is_offline_penalized(9103) is True
        assert offline_income_factor(9103) == Decimal("0.1")

    def test_threshold_boundary(self):
        """★ 边界：59.9 秒 = 全额；60.0 秒 = 打折（判定用的是 `>= 阈值`）。"""
        _mark_offline(9104, 59.9)
        assert is_offline_penalized(9104) is False, "59.9 秒不该算离线"

        _mark_offline(9105, 60.5)
        assert is_offline_penalized(9105) is True, "超过 60 秒必须算离线"

    def test_unknown_user_fails_open(self):
        """★★ 本进程没见过的人（后端刚重启 / 从未连接）→ **全额**。

        这是本功能的**失败方向**约定：`_presence` 是进程内存，重启后为空。
        若这里改成「按离线处理」，一次部署就会把全体玩家的分红罚成十分之一
        —— 而本地开发几乎发现不了（重启完马上有人连上）。
        """
        assert is_offline_penalized(999999) is False
        assert offline_income_factor(999999) == OFFLINE_FACTOR_ONLINE

    def test_multi_device_one_alive_is_online(self):
        """多端：还有任一条连接（手机没关）→ 在线 → 全额。"""
        manager._presence[9106] = _Presence(connections=2, last_offline_at=None)
        assert is_offline_penalized(9106) is False
        # 掉一条（还剩一条）
        manager._presence[9106].connections = 1
        assert is_offline_penalized(9106) is False, "还剩连接时不该算离线"


# ===========================================================================
# 组 3：分红真实入账（真实 distribute_dividend + 内存 SQLite）
# ===========================================================================
async def _balance_of(session, user_id: int) -> Decimal:
    """读某用户当前余额（重新查库，避开 ORM 缓存）。"""
    await session.flush()
    user = await session.get(User, int(user_id))
    assert user is not None
    return money(user.balance)


async def _make_holder(
    session, *, username: str, quantity: str = "10", price: str = "50"
) -> User:
    """造一个「持有班级现货」的玩家（分红只发给持有者）。

    ★★ 【2026-10-16 修正】入参 `entry` 改成 `price`，并**显式钉住当前价**。

    为什么必须改（这是一次真实的全量 pytest 失败，7 条都挂在这里）：
      旧版本传的是 `entry="5"`，注释写着「市值 = 价格(CLS1 初始价 5) × 10 = 50」——
      **但 CLS1（素养班）的初始价一直是 50.00，不是 5**（见 engine/symbols.py，
      自最初提交起就是 50/25/10，从未改过）。
      而分红用的是 `dividend.position_market_value()` → **当前价**（不是成本价）：
        市值 = 50 × 10 = 500，5% → **25.0**
      因此旧期望值 2.5 比真实结果小 10 倍，7 条用例全部失败。

      ★ 为什么会漏这么久：本文件的用例是在「挂机惩罚」那一轮**只写没跑**
        （项目约定不跑 pytest）。同轮写的独立验证脚本也有同一个硬编码假设，
        当时被发现并改成了「按规则推导」，**而 pytest 文件没同步改** ——
        同一个错误假设在两处、只修了一处。这正是 docs/09 那类「两套东西同一份口径」问题。

    ★ 为什么要**显式设置当前价**（而不是继续用初始价）：
      · 断言值与品种表解耦 —— 将来若调整素养班初始价，本文件不会跟着红
        （本文件要测的是「离线打折」，不是「初始价是多少」）；
      · 走生产路径注入（`position.set_current_price`，与 test_trade.py 同一做法），
        不是手改内部字典；
      · `entry_price` 与当前价取同一个值 → 浮盈为 0 →
        资金池里「持有者」不产生盈亏，让恒等式用例**只**考验分红与打折这条路径。

    ⚠️ 关于「测试造数据必须走生产路径」（docs/09 附录 A 的 A6）：
      本文件断言的是**分红这一条路径**的入账金额与恒等式，
      因此持仓记录只需满足 `distribute_dividend` 的读取条件
      （未平仓 + 多头 + 品种在派息名单内）。
      断言用的是**余额变化量**（而不是绝对值），
      所以不会因为「这里没有模拟开仓的保证金记账」而得出假结论。
    """
    # ★ 生产路径注入当前价（不要手改 position 内部字典）
    from app.services.position import set_current_price

    unit_price = Decimal(price)
    set_current_price("CLS1", unit_price)

    user = User(username=username, password_hash="x", balance=Decimal("100000"))
    session.add(user)
    await session.flush()
    session.add(
        Position(
            user_id=user.id,
            symbol="CLS1",          # 素养班：5% / 5 分钟
            side=PositionSide.LONG,  # 分红只发给多头（现货持有）
            quantity=Decimal(quantity),
            entry_price=unit_price,  # 与当前价一致 → 浮盈为 0（见上方说明）
            leverage=1,
            margin=Decimal("50"),
            status=PositionStatus.OPEN,
        )
    )
    await session.flush()
    return user


#: 本文件里所有金额期望值的**推导基准**（写在一处，避免散落的魔法数字）：
#:
#:   CLS1 当前价 50 × 10 手 = 市值 500
#:   素养班比例 5%          → 理论分红 **25.00**
#:   离线 ×0.1              → 实发 **2.50**，少发 **22.50**
#:   注入 0.5 倍            → **12.50**
DIVIDEND_FULL = Decimal("25.0000")
DIVIDEND_OFFLINE = Decimal("2.5000")
DIVIDEND_FORGONE = Decimal("22.5000")


class TestDividendDiscountedForOffline:
    """验证目标：分红那一刻的在线状态决定全额还是十分之一，且账目仍然平。"""

    async def test_online_player_gets_full_dividend(self, session):
        """在线玩家分红正常（全额）—— 需求第 1 条。"""
        user = await _make_holder(session, username="oi_online")
        _mark_online(user.id)

        from app.services.dividend import distribute_dividend

        before = await _balance_of(session, user.id)
        result = await distribute_dividend(session, scope="class", now=1_700_000_000_000)
        after = await _balance_of(session, user.id)

        # 市值 = 当前价(CLS1 = 50) × 10 手 = 500；素养班 5% → 25.0
        assert result.recipients[user.id] == DIVIDEND_FULL
        assert result.offline_discounts == {}, "在线不该有折扣"
        assert after - before == DIVIDEND_FULL, "在线必须全额到账"

    async def test_offline_player_gets_one_tenth(self, session):
        """离线玩家分红 ×0.1 —— 需求第 2 条。"""
        user = await _make_holder(session, username="oi_offline")
        _mark_offline(user.id, 300)  # 断线 5 分钟

        from app.services.dividend import distribute_dividend

        before = await _balance_of(session, user.id)
        result = await distribute_dividend(session, scope="class", now=1_700_000_000_000)
        after = await _balance_of(session, user.id)

        # 理论 25.0 → 实发 2.5，少发 22.5
        assert result.recipients[user.id] == DIVIDEND_OFFLINE, "离线必须只发十分之一"
        assert result.offline_discounts[user.id] == DIVIDEND_FORGONE, "少发额必须被记录"
        assert result.offline_forgone_total == DIVIDEND_FORGONE
        assert after - before == DIVIDEND_OFFLINE, "实际入账的也必须是十分之一"
        assert result.total_dividend == DIVIDEND_OFFLINE, "总额同步变小（资金池要跟着平）"

    async def test_boundary_just_disconnected_still_full(self, session):
        """★ 边界：分红那一刻**刚断线**（< 60 秒）→ 仍算在线 → 全额。

        「不追溯」的另一面：判定只看**此刻**离线的时长，
        因此刚断线的这一轮仍按在线发放（玩家不会因为 30 秒的网络抖动就损失 90%）。
        """
        user = await _make_holder(session, username="oi_just_off")
        _mark_offline(user.id, 5)  # 刚断 5 秒

        from app.services.dividend import distribute_dividend

        result = await distribute_dividend(session, scope="class", now=1_700_000_000_000)
        assert result.recipients[user.id] == DIVIDEND_FULL
        assert result.offline_discounts == {}

    async def test_boundary_reconnect_restores_full(self, session):
        """★ 边界：断线超过阈值后**重连** → 下一轮立刻恢复全额（不追溯、不留后账）。"""
        user = await _make_holder(session, username="oi_reconnect")

        from app.services.dividend import distribute_dividend

        _mark_offline(user.id, 300)
        first = await distribute_dividend(session, scope="class", now=1_700_000_000_000)
        assert first.recipients[user.id] == DIVIDEND_OFFLINE

        _mark_online(user.id)  # 重新连上
        second = await distribute_dividend(session, scope="class", now=1_700_000_300_000)
        assert second.recipients[user.id] == DIVIDEND_FULL, "重连后必须恢复全额"

    async def test_pool_identity_holds_after_discount(self, session):
        """★★ 打折后资金池恒等式仍成立（需求之外的回归保护）。

        恒等式：Σ从亏损者扣的钱 + 系统补 = **实发**分红总额。
        若把打折做在「算出总额之后」，就会出现「少发 90% 但亏损者仍被扣满额」
        —— 那 90% 凭空消失。这条用例就是钉住这一点的。
        """
        holder = await _make_holder(session, username="oi_pool_holder")
        _mark_offline(holder.id, 300)  # 持有者离线 → 总额缩水到 1/10

        # 造一个「巨亏者」：持仓成本远高于现价 → 亏损池足够覆盖分红
        loser = User(username="oi_pool_loser", password_hash="x", balance=Decimal("100000"))
        session.add(loser)
        await session.flush()
        session.add(
            Position(
                user_id=loser.id,
                symbol="MAT",
                side=PositionSide.LONG,
                quantity=Decimal("10"),
                entry_price=Decimal("99999"),  # 成本极高 → 浮亏巨大
                leverage=1,
                margin=Decimal("100"),
                status=PositionStatus.OPEN,
            )
        )
        await session.flush()

        from app.services.dividend import distribute_dividend

        result = await distribute_dividend(session, scope="class", now=1_700_000_000_000)
        plan = result.plan
        assert plan is not None

        # 恒等式：扣款 + 系统补 == 实发总额（一分不差）
        assert money(plan.deducted_total + plan.system_covered) == money(result.total_dividend), (
            "打折后资金池必须仍然平衡：Σ扣款 + 系统补 = 实发总额"
        )
        # 亏损者**不该**被按打折前的金额扣钱
        assert money(plan.deducted_total) <= money(result.total_dividend)
        assert result.total_dividend == DIVIDEND_OFFLINE

        # ★★ 恒等式 B：Σ扣款 + 系统补 == **Σ实际打给每个人的钱**。
        #   ⚠️ 为什么 A（上面那条）不够：若把打折写在「算出 total 之后」，
        #      total_dividend 与 plan 仍然自洽（两边同源），**A 照样绿**，
        #      但 recipients 已被缩小 —— 钱从亏損者兜里出去、没有任何人收到。
        #      （这个漏洞是**注入验证**发现的：把打折挪到求和之后，A 没变红。）
        paid_total = money(sum(result.recipients.values(), Decimal("0")))
        assert money(plan.deducted_total + plan.system_covered) == paid_total, (
            "钱不能凭空消失：Σ扣款 + 系统补 必须等于实际发出去的钱"
        )

    async def test_audit_detail_records_discount(self, session):
        """审计日志要能回答「这笔为什么少了 90%」：received = 实发，offline_forgone = 差额。"""
        user = await _make_holder(session, username="oi_audit")
        _mark_offline(user.id, 300)

        from sqlalchemy import select

        from app.services.dividend import distribute_dividend

        await distribute_dividend(session, scope="class", now=1_700_000_000_000)
        await session.flush()

        rows = list(
            (
                await session.execute(
                    select(AuditLog).where(
                        AuditLog.user_id == user.id, AuditLog.action == "dividend"
                    )
                )
            )
            .scalars()
            .all()
        )
        assert rows, "真实派息必须写审计日志"
        detail = rows[-1].detail
        assert detail["received"] == pytest.approx(2.5), "received 必须是**实发**金额"
        assert detail["offline_discounted"] is True
        assert detail["offline_forgone"] == pytest.approx(22.5)
        # 对账公式：实发 + 少发 == 理论应收（25.0）
        assert detail["received"] + detail["offline_forgone"] == pytest.approx(25.0)

    async def test_injected_factor_also_works(self, session):
        """★ 打折逻辑与在线状态**解耦**：注入 factor 也能生效（便于将来换数据源）。"""
        user = await _make_holder(session, username="oi_injected")
        _mark_online(user.id)  # 在线；但注入一个 0.5 的倍数

        from app.services.dividend import distribute_dividend

        result = await distribute_dividend(
            session,
            scope="class",
            now=1_700_000_000_000,
            factor_for=lambda _uid: Decimal("0.5"),
        )
        assert result.recipients[user.id] == Decimal("12.5000"), "25.0 × 0.5"
        assert result.offline_discounts[user.id] == Decimal("12.5000")

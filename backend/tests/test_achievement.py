# 文件路径: backend/tests/test_achievement.py
# 用途: 成就服务（services/achievement.py）的单元测试。
#
# 测试策略
# ------------------------------------------------------------------
#   分三层：
#     1) 常量与定义完整性 —— 总条数、分类份数、白名单与 handler 一一对应
#     2) check_trigger 纯函数 —— **每条成就逐条判定**：
#        每条给一份「应命中」的数据 + 一份「空数据应不命中」
#     3) 解锁流程（异步、内存 SQLite）—— 写 user_achievements、幂等、广播容错
#
# 【为什么每条都要逐条测】
#   成就的坑不在「逻辑难」，而在「trigger.type 写了但没人实现」——
#   那种情况玩家永远解不开该成就，而且**不报错**。
#   逐条给数据能保证：每个 type 都有对应的 handler 且判定方向正确（该 True 时 True）。
#   同时用「空数据一律 False」反向钉住，避免出现「随便什么事件都解锁」的假阳性。

from __future__ import annotations

from decimal import Decimal
from typing import Any, Dict, List, Tuple

import pytest
import pytest_asyncio
from sqlalchemy import select

from app.constants import (
    ACHIEVEMENTS,
    ACHIEVEMENT_TRIGGER_TYPES,
    EXPECTED_ACHIEVEMENT_COUNT,
    HIDDEN_ACHIEVEMENT_COUNT,
)
from app.models.achievement import Achievement, UserAchievement
from app.models.base import UserRole
from app.models.user import User
from app.services.achievement import (
    ALL_EVENTS,
    EVENT_BALANCE,
    EVENT_LEVERAGE,
    EVENT_LIQUIDATION,
    EVENT_LOAN,
    EVENT_REPAY,
    EVENT_RESET,
    EVENT_ROOFTOP,
    EVENT_SETTLEMENT,
    # ---- AI 量化（A303）_----
    EVENT_STRATEGY_CLOSE,
    EVENT_STRATEGY_DEPOSIT,
    EVENT_STRATEGY_OPEN,
    EVENT_STRATEGY_RUN,
    EVENT_STRATEGY_STATUS,
    TRIGGER_EVENTS,
    TRIGGER_HANDLERS,
    check_achievements,
    check_trigger,
    get_all_achievements,
    get_user_achievements,
    reset_achievement_state,
    safe_check_achievements,
    unlock,
)


# ===========================================================================
# 每条成就 × 「应命中」的数据
# ---------------------------------------------------------------------------
# 结构：code → (event, data)
# 说明：这里的数据是**精心构造的最小触发集**，用来逐条验证判定方向。
#       数值全部取自 constants.py 里该成就的 trigger 定义。
# ===========================================================================
TRIGGER_CASES: Dict[str, Tuple[str, Dict[str, Any]]] = {
    # ---------- 新手村 ----------
    "first_liquidation": (EVENT_LIQUIDATION, {"liquidation_count": 1}),
    "first_loan": (EVENT_LOAN, {"loan_count": 1}),
    "first_negative": (EVENT_SETTLEMENT, {"balance": -1}),
    "first_rooftop": (EVENT_ROOFTOP, {"rooftop_count": 1}),
    "first_big_loss": (EVENT_SETTLEMENT, {"loss_pct": 0.5}),
    # ---------- 资金 ----------
    "double": (EVENT_SETTLEMENT, {"balance": 200000, "initial_balance": 100000}),
    "overnight_rich": (EVENT_SETTLEMENT, {"profit_pct": 1.0}),
    "overnight_poor": (EVENT_SETTLEMENT, {"loss_pct": 1.0}),
    "back_to_zero": (EVENT_SETTLEMENT, {"balance": 0}),
    "on_wind": (EVENT_SETTLEMENT, {"daily_profit_pct": 5.0}),
    "big_victim": (EVENT_SETTLEMENT, {"daily_loss_pct": 5.0}),
    # ---------- 连续 ----------
    "ten_wins": (EVENT_SETTLEMENT, {"win_streak": 10}),
    "ten_losses": (EVENT_SETTLEMENT, {"loss_streak": 10}),
    "twenty_losses": (EVENT_SETTLEMENT, {"loss_streak": 20}),
    "broken": (EVENT_SETTLEMENT, {"loss_pct": 0.5, "continued_trading": True}),
    "thank_you": (EVENT_SETTLEMENT, {"reopen_seconds": 60}),
    # ---------- 布吉天台 ----------
    "spring_forever": (EVENT_RESET, {"last_3_outcomes": ["stay", "stay", "stay"]}),
    "buji_person": (EVENT_RESET, {"last_3_outcomes": ["buji", "buji", "buji"]}),
    "fuck_dealer": (EVENT_RESET, {"last_3_outcomes": ["rooftop", "rooftop", "rooftop"]}),
    # ---------- 杠杆 ----------
    "small_gamble": (EVENT_LEVERAGE, {"leverage": 10}),
    "big_gamble": (EVENT_LEVERAGE, {"leverage": 100}),
    "all_in": (EVENT_LEVERAGE, {"leverage": 1000}),
    "leverage_win": (EVENT_SETTLEMENT, {"leverage": 1000, "pnl": 1}),
    "leverage_lose": (EVENT_SETTLEMENT, {"leverage": 1000, "pnl": -1}),
    # ---------- 贷款 ----------
    "loan_advanced": (EVENT_LOAN, {"amount": 100000}),
    "one_hour_limit": (EVENT_REPAY, {"repay_seconds": 3600}),
    "interest_snowball": (EVENT_REPAY, {"interest": 101, "principal": 100}),
    "rooftop_advanced": (EVENT_ROOFTOP, {"rooftop_count": 5}),
    "sorry_family": (EVENT_LOAN, {"amount": 100000}),
    # ---------- 隐藏 ----------
    "thank_you_market": (EVENT_SETTLEMENT, {"sell_lowest_3": True}),
    "reverse_indicator": (EVENT_SETTLEMENT, {"buy_highest_3": True}),
    "stable_loss": (EVENT_SETTLEMENT, {"stable_loss_10": True}),
    "zen_trade": (EVENT_SETTLEMENT, {"no_trade_1h": True}),
    "liver_king": (EVENT_SETTLEMENT, {"trade_4h": True}),
    "night_owl": (EVENT_SETTLEMENT, {"trade_2_5am": True}),
    "reinstall": (EVENT_RESET, {"reset_count": 5}),
    "not_convinced": (EVENT_LIQUIDATION, {"seconds_since_last_liquidation": 600}),
    # ---------- 拍摄彩蛋 ----------
    "director_son": (EVENT_LIQUIDATION, {"director_liquidation_count": 3}),
    "director_abandoned": (EVENT_LIQUIDATION, {"director_liquidation_count": 10}),
    "insert_victim": (EVENT_LIQUIDATION, {"insert_caused_liquidation": True}),
    "news_victim": (EVENT_SETTLEMENT, {"news_caused_loss": True}),
    "reverse_news": (EVENT_SETTLEMENT, {"news_reverse_win": True}),

    # ---------- 赛博量化（A303，12 条）_----------
    #
    # ★ 这里的数据是“最小触发集”，数值取自 constants.py 里对应 trigger 的阀值。
    # ★ 注意 #1/#2/#3 共用同一个 trigger.type（`strategy_ai_cost_vs_pnl`），
    #   靠 `mode` 区分。三条各自给一份数据，所以两边只差一个参数就能覆盖：
    #   “同一个 type 下不同 mode 的判定互不污染”这件事也被测到了。
    # 账单类（单策略口径，拍板 Q2）
    "cyber_worker": (EVENT_STRATEGY_CLOSE, {"ai_cost": 15000, "strategy_pnl": -500}),
    "reverse_money_printer": (EVENT_STRATEGY_CLOSE, {"ai_cost": 8000, "strategy_pnl": 6000}),
    # ★ pnl = -50（绝对值 < 100）—— Q3 拍板口径
    "cyber_traitor": (EVENT_STRATEGY_CLOSE, {"ai_cost": 6000, "strategy_pnl": -50}),
    # 状态类
    "artificial_idiot": (EVENT_STRATEGY_STATUS, {"strategy_status": "liquidated"}),
    "cyber_pawn": (
        EVENT_STRATEGY_STATUS,
        {"strategy_status": "insufficient_funds", "pool": 50},
    ),
    "cyber_kurumi": (
        EVENT_STRATEGY_STATUS,
        {"strategy_status": "liquidated", "balance": 200000},
    ),
    # 时长 / 入金
    "passive_income": (EVENT_STRATEGY_RUN, {"running_seconds": 86400}),
    "full_stack_leek": (EVENT_STRATEGY_RUN, {"qualified_tiers": ["T1", "T2", "T3"]}),
    "firepower_anxiety": (EVENT_STRATEGY_DEPOSIT, {"deposit_amount": 1000000}),
    # 剧情彩蛋
    # ★ #10 用 EVENT_LIQUIDATION（不是 strategy_*）：判定时刻是“主账户被判为
    #   buji/rooftop”那一刻，而那个信息只在 finalize_liquidation 里存在
    #   （buji/stay 不落库）。
    "flesh_buji_cyber_shenzhen": (
        EVENT_LIQUIDATION,
        {"outcome_code": "buji", "profitable_running_count": 1},
    ),
    "top_hedge": (EVENT_STRATEGY_OPEN, {"hedge_both_losing": True}),
    "foreseen": (EVENT_STRATEGY_STATUS, {"seconds_before_black_swan": 30}),
}


# ===========================================================================
# 夹具
# ===========================================================================
@pytest_asyncio.fixture
async def player(session):
    """一个普通玩家。"""
    user = User(username="achiever", role=UserRole.PLAYER, balance=Decimal("100000"))
    session.add(user)
    await session.flush()
    return user


async def unlocked_codes(session, user_id: int) -> set[str]:
    """取用户已解锁的成就 code 集合。"""
    stmt = (
        select(Achievement.code)
        .join(UserAchievement, UserAchievement.achievement_id == Achievement.id)
        .where(UserAchievement.user_id == user_id)
    )
    return {row for row in (await session.execute(stmt)).scalars().all()}


# ===========================================================================
# 组 1：常量与定义完整性
# ===========================================================================
class TestDefinitions:
    """验证目标：全部成就定义与 trigger.type 的映射关系完整、无遗漏。"""

    def test_all_specs_have_trigger_case(self):
        """★ 测试覆盖度自检：每条成就都必须有对应的「应命中」用例。

        这条断言的价值：以后新增成就（往 constants.py 里加一条）而忘了加测试，
        它会立刻失败，而不是让新成就静默地没有测试。
        ★ 本轮（A303）加了 12 条成就，它确实当场变红并点名了 12 个 code ——
          这正是它应该做的事。
        """
        defined = {spec.code for spec in ACHIEVEMENTS}
        covered = set(TRIGGER_CASES)
        assert defined == covered, (
            f"缺少用例的成就: {sorted(defined - covered)}；"
            f"多余用例: {sorted(covered - defined)}"
        )

    def test_every_trigger_type_has_handler(self):
        """★ 每个 trigger.type 都必须有判定实现（否则该成就永远解不开）。"""
        assert ACHIEVEMENT_TRIGGER_TYPES == set(TRIGGER_HANDLERS), (
            f"白名单与实现不一致：缺少 {sorted(ACHIEVEMENT_TRIGGER_TYPES - set(TRIGGER_HANDLERS))}"
        )
        # ★ 不再写死 type 数量：数量从白名单派生（S33）。
        #   “数量对得上”本身没有独立价值 —— 上面那条集合相等才是真判据。
        assert len(TRIGGER_HANDLERS) == len(ACHIEVEMENT_TRIGGER_TYPES)

    def test_every_trigger_type_has_event_mapping(self):
        """每个 trigger.type 都必须声明「由哪些事件驱动」。"""
        assert ACHIEVEMENT_TRIGGER_TYPES == set(TRIGGER_EVENTS), (
            f"缺少事件映射: {sorted(ACHIEVEMENT_TRIGGER_TYPES - set(TRIGGER_EVENTS))}"
        )

    def test_event_mapping_uses_known_events(self):
        """事件映射里不能出现未定义的事件名（否则永远不会被触发）。"""
        for trigger_type, events in TRIGGER_EVENTS.items():
            unknown = set(events) - ALL_EVENTS
            assert not unknown, f"{trigger_type} 引用了未知事件: {sorted(unknown)}"

    def test_all_events_used_by_at_least_one_trigger(self):
        """每个事件名至少被一个 trigger.type 使用（防止定义了个没人用的事件）。"""
        used = set()
        for events in TRIGGER_EVENTS.values():
            used |= set(events)
        unused = ALL_EVENTS - used
        assert not unused, f"以下事件没有任何成就使用: {sorted(unused)}"

    def test_get_all_achievements_filters_hidden(self):
        """默认不返回隐藏成就；显式要求时才返回。"""
        visible = get_all_achievements()
        everything = get_all_achievements(include_hidden=True)

        assert len(everything) == EXPECTED_ACHIEVEMENT_COUNT
        assert len(visible) == EXPECTED_ACHIEVEMENT_COUNT - HIDDEN_ACHIEVEMENT_COUNT
        assert all(not spec.hidden for spec in visible)


# ===========================================================================
# 组 2：check_trigger 逐条判定（每条 × 命中 / 不命中）
# ===========================================================================
class TestTriggerPositive:
    """验证目标：每条成就在「构造数据」下都能命中。"""

    @pytest.mark.parametrize(
        "code", sorted(TRIGGER_CASES), ids=sorted(TRIGGER_CASES)
    )
    def test_trigger_hits(self, code):
        """★ 每条成就逐条：给定「应命中」数据 → True。"""
        event, data = TRIGGER_CASES[code]
        spec = next(s for s in ACHIEVEMENTS if s.code == code)
        assert check_trigger(spec.trigger, event, data) is True, (
            f"{code} 未命中（trigger={spec.trigger} event={event} data={data}）"
        )


class TestTriggerNegative:
    """验证目标：空数据下一律不命中（防假阳性）。"""

    @pytest.mark.parametrize("code", sorted(TRIGGER_CASES), ids=sorted(TRIGGER_CASES))
    def test_empty_context_never_hits(self, code):
        """★ 每条成就逐条：空上下文 → 一律 False。

        这条比「正向命中」更重要：它保证成就不会因为「缺少判断」而乱解锁。
        （例如 balance 取不到时，`None <= 0` 若没做防护就会 TypeError 或误判。）
        """
        event, _data = TRIGGER_CASES[code]
        spec = next(s for s in ACHIEVEMENTS if s.code == code)
        assert check_trigger(spec.trigger, event, {}) is False, (
            f"{code} 在空数据下竟然命中了（trigger={spec.trigger}）"
        )

    @pytest.mark.parametrize("code", sorted(TRIGGER_CASES), ids=sorted(TRIGGER_CASES))
    def test_wrong_event_never_hits(self, code):
        """★ 每条成就逐条：事件不对口 → False（防止「串味」）。

        例如平仓事件不应解锁「借款类」成就，即使数据里恰好带了 amount。
        """
        _event, data = TRIGGER_CASES[code]
        spec = next(s for s in ACHIEVEMENTS if s.code == code)
        trigger_type = spec.trigger["type"]
        allowed = TRIGGER_EVENTS[trigger_type]
        # 找一个不属于该 type 的事件
        other = next(e for e in sorted(ALL_EVENTS) if e not in allowed)
        assert check_trigger(spec.trigger, other, data) is False, (
            f"{code} 在无关事件 {other} 下命中了"
        )


class TestTriggerEdgeCases:
    """验证目标：边界、异常输入、未知类型的行为。"""

    @pytest.mark.parametrize(
        "trigger",
        [
            None,
            {},
            {"type": ""},
            {"type": None},
            "not-a-dict",
        ],
    )
    def test_malformed_trigger_returns_false(self, trigger):
        """结构非法的 trigger → False（不抛异常）。"""
        assert check_trigger(trigger, EVENT_SETTLEMENT, {}) is False

    def test_unknown_type_warns_and_returns_false(self, caplog):
        """★ 未知 trigger.type → 记 warning 且返回 False（需求明确要求）。"""
        reset_achievement_state()
        with caplog.at_level("WARNING"):
            result = check_trigger({"type": "type_that_does_not_exist"}, EVENT_SETTLEMENT, {})
        assert result is False
        assert any("未知的成就 trigger.type" in rec.message for rec in caplog.records)

    def test_unknown_type_warns_only_once(self, caplog):
        """★ 未知类型只警告一次（避免每个 tick / 每笔结算刷屏）。"""
        reset_achievement_state()
        with caplog.at_level("WARNING"):
            for _ in range(20):
                check_trigger({"type": "another_unknown_type"}, EVENT_SETTLEMENT, {})
        warnings = [r for r in caplog.records if "未知的成就 trigger.type" in r.message]
        assert len(warnings) == 1, f"应只警告一次，实际 {len(warnings)} 次"

    def test_threshold_is_inclusive(self):
        """>= 与 <= 都是闭区间（阈值本身算命中）。"""
        assert check_trigger({"type": "leverage", "value": 10}, EVENT_LEVERAGE, {"leverage": 10})
        assert check_trigger(
            {"type": "loss_pct", "value": 0.5}, EVENT_SETTLEMENT, {"loss_pct": 0.5}
        )

    def test_just_below_threshold_misses(self):
        """略低于阈值不命中（防止把 >= 写成 > 的复制粘贴错误）。"""
        assert not check_trigger(
            {"type": "leverage", "value": 10}, EVENT_LEVERAGE, {"leverage": 9}
        )
        assert not check_trigger(
            {"type": "loss_pct", "value": 0.5}, EVENT_SETTLEMENT, {"loss_pct": 0.49}
        )

    def test_loss_streak_20_implies_10(self):
        """连亏 20 次时，要求 10 次的成就也应命中（阈值单调性）。"""
        assert check_trigger(
            {"type": "loss_streak", "count": 10}, EVENT_SETTLEMENT, {"loss_streak": 20}
        )
        assert check_trigger(
            {"type": "loss_streak", "count": 20}, EVENT_SETTLEMENT, {"loss_streak": 20}
        )

    def test_bool_is_not_treated_as_number(self):
        """★ bool 是 int 的子类，必须被拦掉：True 不能被当成 1 来比较。"""
        # leverage=True 不应命中 value=1
        assert not check_trigger({"type": "leverage", "value": 1}, EVENT_LEVERAGE, {"leverage": True})

    def test_string_numbers_are_accepted(self):
        """数字以字符串形式给出也能判定（调用方常从 JSON / Decimal 转来）。"""
        assert check_trigger({"type": "leverage", "value": 10}, EVENT_LEVERAGE, {"leverage": "10"})
        assert check_trigger(
            {"type": "leverage", "value": 10}, EVENT_LEVERAGE, {"leverage": Decimal("10")}
        )

    def test_reset_3_requires_exactly_three_outcomes(self):
        """「最近三次」必须恰好三次才判定（不足三次不解锁）。"""
        trigger = {"type": "reset_3_all_buji"}
        assert not check_trigger(trigger, EVENT_RESET, {"last_3_outcomes": ["buji", "buji"]})
        assert not check_trigger(trigger, EVENT_RESET, {"last_3_outcomes": []})
        assert not check_trigger(
            trigger, EVENT_RESET, {"last_3_outcomes": ["buji", "buji", "buji", "buji"]}
        )
        assert check_trigger(trigger, EVENT_RESET, {"last_3_outcomes": ["buji", "buji", "buji"]})

    def test_reset_3_mixed_outcomes_miss(self):
        """混合结局不解锁任何一条「三次全 X」。"""
        for code, expected in (
            ("spring_forever", "stay"),
            ("buji_person", "buji"),
            ("fuck_dealer", "rooftop"),
        ):
            spec = next(s for s in ACHIEVEMENTS if s.code == code)
            assert not check_trigger(
                spec.trigger, EVENT_RESET, {"last_3_outcomes": ["stay", "buji", "rooftop"]}
            ), f"{code} 不应在混合结局下命中（期望全 {expected}）"

    def test_negative_pnl_does_not_satisfy_profit(self):
        """亏损不应命中盈利类成就，反之亦然。"""
        assert not check_trigger(
            {"type": "leverage_win", "value": 1000},
            EVENT_SETTLEMENT,
            {"leverage": 1000, "pnl": -1},
        )
        assert not check_trigger(
            {"type": "leverage_loss", "value": 1000},
            EVENT_SETTLEMENT,
            {"leverage": 1000, "pnl": 1},
        )

    def test_low_leverage_does_not_satisfy_high_leverage_achievement(self):
        """低杠杆不开高杠杆成就（3 档阈值互不串）。"""
        assert not check_trigger(
            {"type": "leverage", "value": 100}, EVENT_LEVERAGE, {"leverage": 10}
        )
        assert not check_trigger(
            {"type": "leverage", "value": 1000}, EVENT_LEVERAGE, {"leverage": 100}
        )

    def test_handler_exception_is_swallowed(self, monkeypatch, caplog):
        """★ handler 内部异常被吞掉（成就判定绝不能拖垮业务写路径）。"""
        reset_achievement_state()

        def _boom(trig, ctx):  # noqa: ANN001
            raise RuntimeError("模拟 handler 崩溃")

        monkeypatch.setitem(TRIGGER_HANDLERS, "leverage", _boom)
        with caplog.at_level("WARNING"):
            result = check_trigger({"type": "leverage", "value": 1}, EVENT_LEVERAGE, {"leverage": 5})
        assert result is False
        assert any("判定异常" in rec.message for rec in caplog.records)


# ===========================================================================
# 组 3：解锁流程
# ===========================================================================
class TestUnlock:
    """验证目标：写入 user_achievements、幂等、返回新解锁列表。"""

    async def test_unlock_writes_record(self, session, seed_achievements, player):
        """解锁写入一条记录。"""
        achievement_id = (
            await session.execute(select(Achievement.id).where(Achievement.code == "double"))
        ).scalar_one()

        link = await unlock(session, player.id, achievement_id)
        assert link.user_id == player.id
        assert link.achievement_id == achievement_id
        assert link.unlocked_at is not None
        assert await unlocked_codes(session, player.id) == {"double"}

    async def test_check_achievements_unlocks_on_hit(
        self, session, seed_achievements, player
    ):
        """事件命中 → 落库并返回新解锁列表。"""
        newly = await check_achievements(
            session, player, EVENT_LEVERAGE, {"leverage": 10}, notify=False
        )
        codes = {item.code for item in newly}
        assert "small_gamble" in codes
        assert await unlocked_codes(session, player.id) == codes

    async def test_unlocked_achievement_not_returned_again(
        self, session, seed_achievements, player
    ):
        """★ 幂等：已解锁的成就不会重复返回、不会重复写入。"""
        first = await check_achievements(
            session, player, EVENT_LEVERAGE, {"leverage": 10}, notify=False
        )
        assert first

        second = await check_achievements(
            session, player, EVENT_LEVERAGE, {"leverage": 10}, notify=False
        )
        assert second == [], "已解锁的成就不应再次返回"

        total = (
            await session.execute(select(UserAchievement).where(UserAchievement.user_id == player.id))
        ).scalars().all()
        assert len(total) == len(first), "不应产生重复解锁记录"

    async def test_single_event_unlocks_multiple_milestones(
        self, session, seed_achievements, player
    ):
        """★ 一次开仓同时点亮多个里程碑（10 倍 → 小赌怡情；100 倍 → 小赌 + 大赌）。

        这验证了「阈值单调性」在真实解锁路径上也成立。
        """
        newly = await check_achievements(
            session, player, EVENT_LEVERAGE, {"leverage": 100}, notify=False
        )
        codes = {item.code for item in newly}
        assert {"small_gamble", "big_gamble"} <= codes
        assert "all_in" not in codes

    async def test_all_in_unlocks_three_leverage_achievements(
        self, session, seed_achievements, player
    ):
        """1000 倍一次点亮三档杠杆成就。"""
        newly = await check_achievements(
            session, player, EVENT_LEVERAGE, {"leverage": 1000}, notify=False
        )
        codes = {item.code for item in newly}
        assert {"small_gamble", "big_gamble", "all_in"} <= codes

    async def test_balance_achievements_use_db_balance(
        self, session, seed_achievements, player
    ):
        """余额类成就从 DB 的 user 对象取余额（调用方无需传）。"""
        player.balance = Decimal("250000")
        await session.flush()

        newly = await check_achievements(session, player, EVENT_BALANCE, notify=False)
        codes = {item.code for item in newly}
        assert "double" in codes, "资金翻倍应解锁「双倍快乐」"

    async def test_negative_balance_unlocks(self, session, seed_achievements, player):
        """余额为负 → 「负翁」。"""
        player.balance = Decimal("-1")
        await session.flush()

        newly = await check_achievements(session, player, EVENT_BALANCE, notify=False)
        assert "first_negative" in {item.code for item in newly}

    async def test_context_data_overrides_derived(
        self, session, seed_achievements, player
    ):
        """调用方传的 data 优先于自动推导的值。"""
        # 玩家余额是正的，但调用方明确说「本次是亏损事件」
        newly = await check_achievements(
            session, player, EVENT_SETTLEMENT, {"loss_pct": 0.5}, notify=False
        )
        assert "first_big_loss" in {item.code for item in newly}

    async def test_safe_wrapper_returns_empty_on_failure(
        self, session, seed_achievements, player, monkeypatch
    ):
        """★ safe_check_achievements 在任何异常下都返回空列表（不向外抛）。"""
        import app.services.achievement as module

        async def _boom(*args, **kwargs):  # noqa: ANN002, ANN003
            raise RuntimeError("模拟成就模块崩溃")

        monkeypatch.setattr(module, "check_achievements", _boom)
        result = await safe_check_achievements(session, player, EVENT_LEVERAGE, {"leverage": 100})
        assert result == []

    async def test_unknown_event_returns_empty(self, session, seed_achievements, player, caplog):
        """未知事件名 → 记 warning 并返回空（不抛异常）。"""
        with caplog.at_level("WARNING"):
            result = await check_achievements(session, player, "event_that_does_not_exist")
        assert result == []
        assert any("未知的成就事件名" in rec.message for rec in caplog.records)


# ===========================================================================
# 组 4：降级与容错
# ===========================================================================
class TestGracefulDegradation:
    """验证目标：成就定义缺失 / 表不可用时，判定优雅降级而非让业务崩。"""

    async def test_no_definitions_seeded_returns_empty_and_warns(
        self, session, player, caplog
    ):
        """★ achievements 表为空（未灌库）→ 返回空 + 一次性告警，不抛异常。"""
        reset_achievement_state()
        with caplog.at_level("WARNING"):
            newly = await check_achievements(
                session, player, EVENT_LEVERAGE, {"leverage": 1000}, notify=False
            )
        assert newly == []
        assert any("尚未灌库" in rec.message for rec in caplog.records)

        # 第二次不再重复告警（避免刷屏）
        caplog.clear()
        with caplog.at_level("WARNING"):
            await check_achievements(session, player, EVENT_LEVERAGE, {"leverage": 1000}, notify=False)
        assert not [r for r in caplog.records if "尚未灌库" in r.message]

    async def test_missing_definition_for_code_warns(
        self, session, seed_achievements, player, caplog
    ):
        """代码里有定义、库里缺该条 → 只告警不崩（提示重跑 seed_data）。"""
        from sqlalchemy import delete as sa_delete

        reset_achievement_state()
        # 删掉一条定义，模拟「新增成就后忘了重跑 seed」
        await session.execute(sa_delete(Achievement).where(Achievement.code == "small_gamble"))
        await session.flush()

        with caplog.at_level("WARNING"):
            await check_achievements(session, player, EVENT_LEVERAGE, {"leverage": 10}, notify=False)

        assert any("请重跑" in rec.message for rec in caplog.records)

    async def test_broadcast_failure_is_swallowed(
        self, session, seed_achievements, player, monkeypatch
    ):
        """★ WebSocket 推送失败不影响解锁落库。"""
        import app.services.broadcast as broadcast_module

        async def _boom(*args, **kwargs):  # noqa: ANN002, ANN003
            raise RuntimeError("模拟 WS 断开")

        monkeypatch.setattr(broadcast_module, "broadcast_achievement", _boom)

        newly = await check_achievements(
            session, player, EVENT_LEVERAGE, {"leverage": 100}, notify=True
        )
        # 解锁仍然成功落库
        assert newly
        assert await unlocked_codes(session, player.id) == {item.code for item in newly}


# ===========================================================================
# 组 5：查询
# ===========================================================================
class TestQueries:
    """验证目标：已解锁列表的字段与排序。"""

    async def test_get_user_achievements_returns_sorted(self, session, seed_achievements, player):
        """已解锁列表含名称/描述/时间，且按解锁时间倒序。"""
        await check_achievements(session, player, EVENT_LEVERAGE, {"leverage": 1000}, notify=False)

        items = await get_user_achievements(session, player.id)
        assert len(items) >= 3
        for item in items:
            assert item.code
            assert item.name
            assert item.unlocked_at is not None

        times: List[Any] = [item.unlocked_at for item in items]
        assert times == sorted(times, reverse=True), "应按解锁时间倒序"

    async def test_get_user_achievements_empty(self, session, player):
        """没有解锁记录时返回空列表。"""
        assert await get_user_achievements(session, player.id) == []

    async def test_achievement_info_as_dict(self, session, seed_achievements, player):
        """as_dict 可直接序列化（供 API / 广播复用）。"""
        await check_achievements(session, player, EVENT_LEVERAGE, {"leverage": 10}, notify=False)
        items = await get_user_achievements(session, player.id)
        payload = items[0].as_dict()
        assert set(payload) == {"code", "name", "description", "unlocked_at"}
        assert isinstance(payload["unlocked_at"], str)

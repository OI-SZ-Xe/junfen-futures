# 文件路径: backend/app/services/achievement_condition.py
# 用途: 把成就定义里的 trigger（**机器判定用**）翻译成**人类可读的中文解锁条件**。
#
# ★★ 为什么需要这个模块（撤销 docs/08 A58 的旧裁定）
# ------------------------------------------------------------------
#   旧裁定（A58）：「成就解锁条件不显示，且明确写出『解锁条件不公开』」。
#   理由是后端刻意不下发 trigger，前端拿不到这个信息 —— 所以任何
#   「达成条件：XXX」的文案都只能是**编的**。
#
#   新需求：玩家希望看到「怎么操作得到了这个成就」。
#   正确的做法**不是**把原始 trigger（`{"type":"liquidation","count":1}`）下发给前端 ——
#   那有两个坏处：① 剧透；② 前端可能误把它当规则来源，与后端判定不一致时扯皮。
#
#   正确做法是：**后端翻译**，只下发一句中文。
#   本模块就是那唯一的翻译器（single source of truth）：
#     · 触发判定在 `services/achievement.py`（TRIGGER_HANDLERS / TRIGGER_EVENTS）
#     · 条件文案在本模块（_DESCRIBERS）
#   两者都以 `constants.ACHIEVEMENT_TRIGGER_TYPES`（34 个 type）为准，
#   并且都在**导入期自检**是否一一对应 —— 少一个就 `RuntimeError`，
#   而不是静默地给玩家显示一句「达成特定条件」。
#
# ★ 边界（谁负责什么）
#   · 本模块**只做文本**：不碰数据库、不碰网络、不 import models。
#     因此它可以被 API 层、脚本、测试随意 import，不会造成循环依赖
#     （本项目在 `ws/__init__.py` 上踩过循环导入，那条纪律要留着）。
#   · 「未解锁的隐藏成就不显示条件」这条**规则**由 `condition_text_for()` 表达，
#     但**是否把该成就放进列表**仍然由 API 层决定（未解锁的隐藏成就根本不出现在
#     `/achievement/list` 里，只给一个数量）—— 本模块不改变那个既有行为。
#
# ★ 数值口径（必须与后端判定一致，否则文案会骗人）
#   · `*_pct` 一律是**比率**：0.5 → 50%，1.0 → 100%，5.0 → 500%
#     （与 `services/achievement.py` 的 handler 及前端 `formatPercent` 同口径）。
#   · 金额 ≥ 1 万且能整除 1 万时写成「N 万」（100000 → 「10 万」）。
#   · 时间写成中文时长（3600 → 「1 小时」，600 → 「10 分钟」，90 → 「90 秒」）。
#
# ★ 未知 type 兜底：`FALLBACK_TEXT`（「达成特定条件」），**不抛异常**
#   （库里可能先出现数据、代码还没更新；那种情况下给一句中性文案比报 500 好）。
#   注意区分两类「不知道」：
#     a) type 在白名单里但本模块忘了写描述 → **导入期就炸**（编码错误，必须开发期暴露）
#     b) type 不在白名单里（脏数据 / 版本不同步）→ 运行时兜底，不炸

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any, Callable, Dict, Mapping, Optional

from app.constants import ACHIEVEMENT_TRIGGER_TYPES

__all__ = [
    "CONDITION_FALLBACK_TEXT",
    "describe_condition",
    "condition_text_for",
]

#: 未知 / 不可解析的 trigger 的兜底文案。
#: ⚠️ 这句会被玩家看到，所以它**不是错误信息**，而是中性描述。
CONDITION_FALLBACK_TEXT: str = "达成特定条件"


# ===========================================================================
# 数值格式化（全部**不抛异常**：解析失败返回兜底词）
# ===========================================================================
def _dec(value: Any) -> Optional[Decimal]:
    """把 trigger 里的参数转成 Decimal；无法转换返回 None。

    ⚠️ 为什么什么都接受：trigger 来自 JSONB，同一个数字可能是 int / float / str
      （例如 `{"value": "100000"}`）。这里统一成 Decimal 再排版，
      避免出现「使用 1000.0 倍杠杆」这种文案。
    ⚠️ bool 必须拦掉：`True` 是 `int` 的子类，不拦会渲染成「1」。
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float, Decimal)):
        try:
            return Decimal(str(value))
        except (ArithmeticError, InvalidOperation):
            return None
    if isinstance(value, str):
        try:
            return Decimal(value.strip())
        except (ArithmeticError, InvalidOperation, ValueError):
            return None
    return None


def _plain(value: Any, default: str = "若干") -> str:
    """数字文本：1000 → "1000"，10.0 → "10"，2.5 → "2.5"；解析失败 → default。"""
    number = _dec(value)
    if number is None:
        return default
    if number == number.to_integral_value():
        return str(int(number))
    return format(number.normalize(), "f")


def _money(value: Any, default: str = "若干") -> str:
    """金额文本：100000 → "10 万"（用户示例即此口径）；无法整除则原样输出。"""
    number = _dec(value)
    if number is None:
        return default
    if number >= 10000 and number % 10000 == 0:
        return f"{int(number // 10000)} 万"
    return _plain(value, default)


def _percent(value: Any, default: str = "若干") -> str:
    """比率 → 百分比：0.5 → "50%"，1.0 → "100%"，5.0 → "500%"。"""
    number = _dec(value)
    if number is None:
        return default
    return f"{_plain(number * 100, default)}%"


def _duration(seconds: Any, default: str = "若干时间") -> str:
    """秒 → 中文时长：3600 → "1 小时"，600 → "10 分钟"，90 → "90 秒"。"""
    number = _dec(seconds)
    if number is None or number <= 0:
        return default
    if number % 3600 == 0:
        return f"{_plain(number / 3600, default)} 小时"
    if number % 60 == 0:
        return f"{_plain(number / 60, default)} 分钟"
    return f"{_plain(number, default)} 秒"


def _times(count: Any) -> str:
    """次数文本：1 → "第一次"，5 → "第 5 次"（用于「第一次爆仓时解锁」这类句式）。"""
    number = _dec(count)
    if number is None:
        return "第一次"
    if number == 1:
        return "第一次"
    return f"第 {_plain(count)} 次"


# ===========================================================================
# 34 个 trigger.type → 文案生成器
# ---------------------------------------------------------------------------
# 参数名与 `services/achievement.py` 的 handler 一一对应
# （count / value / seconds 三种；handler 里 `trig.get(...)` 的默认值也照抄，
#  这样「没写参数的 trigger」也能得到与判定一致的文案）。
# ===========================================================================
def _t_liquidation(trig: Mapping[str, Any]) -> str:
    """累计爆仓次数 ≥ count（默认 1）。"""
    return f"{_times(trig.get('count', 1))}爆仓时解锁"


def _t_rooftop(trig: Mapping[str, Any]) -> str:
    """累计上天台次数 ≥ count（默认 1）。"""
    return f"{_times(trig.get('count', 1))}上天台时解锁"


def _t_liquidation_within(trig: Mapping[str, Any]) -> str:
    """爆仓后 seconds 秒内再次爆仓（默认 600 = 10 分钟）。"""
    return f"爆仓后 {_duration(trig.get('seconds', 600))}内再次爆仓时解锁"


def _t_director_liquidate(trig: Mapping[str, Any]) -> str:
    """被导演强平次数 ≥ count。

    ⚠️ 这里不用 `_times()`：「第 N 次被导演强平」读起来比「第N次被导演强平后解锁」
      更自然，因此固定写「被导演强平 N 次时解锁」。
    """
    return f"被导演强平 {_plain(trig.get('count', 1))} 次时解锁"


def _t_insert_liquidation(trig: Mapping[str, Any]) -> str:
    """被导演插针导致爆仓。"""
    return "被导演插针导致爆仓时解锁"


def _t_loan(trig: Mapping[str, Any]) -> str:
    """贷款：带 count = 「第 N 次借款」；带 value = 「单笔贷款超过 N」。

    与 handler 的优先级**完全一致**（先 count 后 value），
    否则会出现「文案说超过 10 万，实际第一次借款就解锁」这种不一致。
    """
    if "count" in trig:
        return f"{_times(trig.get('count', 1))}借款时解锁"
    if "value" in trig:
        return f"单笔贷款超过 {_money(trig.get('value'))}时解锁"
    return "借款时解锁"


def _t_loan_repay_within(trig: Mapping[str, Any]) -> str:
    """借款后 seconds 秒内还清（value=3600 = 1 小时极限）。"""
    return f"借款后 {_duration(trig.get('value', 3600))}内还清时解锁"


def _t_interest_over_principal(trig: Mapping[str, Any]) -> str:
    """利息超过本金。"""
    return "利息超过本金时解锁"


def _t_negative(trig: Mapping[str, Any]) -> str:
    """资产为负（穿仓）。"""
    return f"资产{_times(trig.get('count', 1))}变为负数时解锁"


def _t_balance_double(trig: Mapping[str, Any]) -> str:
    """资产翻倍（≥ 初始资金 × 2）。"""
    return "资产翻倍时解锁"


def _t_balance_zero(trig: Mapping[str, Any]) -> str:
    """资产归零（≤ 0）。"""
    return "资产归零时解锁"


def _t_profit_pct(trig: Mapping[str, Any]) -> str:
    """单笔盈利比例 ≥ value。"""
    return f"单笔盈利达到 {_percent(trig.get('value'))}时解锁"


def _t_loss_pct(trig: Mapping[str, Any]) -> str:
    """单笔亏损比例 ≥ value。"""
    return f"单笔亏损达到 {_percent(trig.get('value'))}时解锁"


def _t_daily_profit_pct(trig: Mapping[str, Any]) -> str:
    """单日盈利比例 ≥ value。"""
    return f"单日盈利达到 {_percent(trig.get('value'))}时解锁"


def _t_daily_loss_pct(trig: Mapping[str, Any]) -> str:
    """单日亏损比例 ≥ value。"""
    return f"单日亏损达到 {_percent(trig.get('value'))}时解锁"


def _t_win_streak(trig: Mapping[str, Any]) -> str:
    """连胜 ≥ count。"""
    return f"连续盈利 {_plain(trig.get('count', 1))} 次时解锁"


def _t_loss_streak(trig: Mapping[str, Any]) -> str:
    """连亏 ≥ count。"""
    return f"连续亏损 {_plain(trig.get('count', 1))} 次时解锁"


def _t_loss_pct_continue(trig: Mapping[str, Any]) -> str:
    """亏损比例达标且**继续交易**。"""
    return f"单笔亏损达到 {_percent(trig.get('value'))}后继续交易时解锁"


def _t_reopen_within(trig: Mapping[str, Any]) -> str:
    """爆仓后 seconds 秒内再次开仓（默认 60）。"""
    return f"爆仓后 {_duration(trig.get('seconds', 60))}内再次开仓时解锁"


def _t_reset(trig: Mapping[str, Any]) -> str:
    """重置次数 ≥ count。"""
    return f"重置账号 {_plain(trig.get('count', 1))} 次时解锁"


def _t_reset_3_stay(trig: Mapping[str, Any]) -> str:
    """最近三次重开都留在深圳实验。"""
    return "连续三次重置后都选择留在深圳实验时解锁"


def _t_reset_3_buji(trig: Mapping[str, Any]) -> str:
    """最近三次重开都去布吉中学。"""
    return "连续三次重置后都前往布吉中学时解锁"


def _t_reset_3_rooftop(trig: Mapping[str, Any]) -> str:
    """最近三次重开都上天台。"""
    return "连续三次重置后都上天台时解锁"


def _t_leverage(trig: Mapping[str, Any]) -> str:
    """使用杠杆 ≥ value（10 / 100 / 1000）。"""
    return f"使用 {_plain(trig.get('value'))} 倍杠杆时解锁"


def _t_leverage_win(trig: Mapping[str, Any]) -> str:
    """高杠杆且盈利。"""
    return f"使用 {_plain(trig.get('value'))} 倍杠杆且盈利时解锁"


def _t_leverage_loss(trig: Mapping[str, Any]) -> str:
    """高杠杆且亏损。"""
    return f"使用 {_plain(trig.get('value'))} 倍杠杆且亏损时解锁"


def _t_sell_lowest_3(trig: Mapping[str, Any]) -> str:
    """连续三次卖在最低点。"""
    return "连续 3 次卖在最低点时解锁"


def _t_buy_highest_3(trig: Mapping[str, Any]) -> str:
    """连续三次买在最高点。"""
    return "连续 3 次买在最高点时解锁"


def _t_stable_loss_10(trig: Mapping[str, Any]) -> str:
    """连续十次亏损且金额相近。"""
    return "连续 10 次金额相近的亏损时解锁"


def _t_no_trade_1h(trig: Mapping[str, Any]) -> str:
    """连续一小时未交易。"""
    return "连续 1 小时不交易时解锁"


def _t_trade_4h(trig: Mapping[str, Any]) -> str:
    """连续交易四小时。"""
    return "连续交易 4 小时时解锁"


def _t_trade_2_5am(trig: Mapping[str, Any]) -> str:
    """凌晨 2~5 点交易。"""
    return "在凌晨 2~5 点交易时解锁"


def _t_news_loss(trig: Mapping[str, Any]) -> str:
    """根据新闻交易后亏损。"""
    return "根据新闻交易后亏损时解锁"


def _t_news_reverse_win(trig: Mapping[str, Any]) -> str:
    """根据新闻反向交易后盈利。"""
    return "根据新闻反向交易后盈利时解锁"


# ---------------------------------------------------------------------------
# AI 量化（2026-10-18，A303）
#
# ★ 文案原则（与现有 34 条一致）：**只说玩家看得懂的操作/现象，不报内部字段名**。
#   “累计 AI 消耗”这种词在 UI 上叫“算力”，所以文案里用“算力”。
# ★ 不剧透数值的原则只适用于**隐藏成就**：隐藏成就未解锁时
#   condition_text 会被 API 层置为 None（前端显示「???」），
#   所以这里写的具体数字不会提前泄露。而非隐藏成就需要让玩家知道怎么拿。
# ---------------------------------------------------------------------------
def _t_strategy_ai_cost_vs_pnl(trig: Mapping[str, Any]) -> str:
    """账单类：#1/#2/#3，按 mode 分别给文案。"""
    mode = str(trig.get("mode") or "negative")
    cost_text = _plain(trig.get("min_cost"))
    if mode == "cost_over_pnl":
        return f"单个策略消耗算力超过 {cost_text} 点且算力花得比赚得多时解锁"
    if mode == "small_loss":
        # ★ “不赔不赚”比“|盈亏| < 100”好懂：玩家不需要知道内部是绝对值口径
        return (
            f"单个策略消耗算力超过 {cost_text} 点、但累计盈亏几乎为 0（不赔不赚）时解锁"
        )
    return f"单个策略消耗算力超过 {cost_text} 点且累计亏损时解锁"


def _t_strategy_status(trig: Mapping[str, Any]) -> str:
    """状态类：#4/#7/#9，按 status 与可选阀值拼文案。"""
    status = str(trig.get("status") or "")

    # 基础动作描述
    if status == "liquidated":
        base = "策略仓爆仓时"
    elif status == "insufficient_funds":
        base = "策略因算力不足而停工"
    elif status == "stopped":
        base = "停止策略时"
    elif status == "paused":
        base = "暂停策略时"
    else:
        base = "策略状态变化时"

    # 附加条件（按触发里的实际参数决定写哪几句）
    extra: list[str] = []
    if "max_pool" in trig:
        extra.append(f"此时池子余额不足 {_plain(trig['max_pool'])} 点")
    if "min_balance" in trig:
        extra.append(f"且主账户余额不低于 {_money(trig['min_balance'])}")

    if extra:
        # ★ 用“，”而不是“且”拼接：两个附加条件若都存在，两句“且”会很难读
        return base + "，" + "，".join(extra) + "时解锁"
    return base + "解锁"


def _t_strategy_running_hours(trig: Mapping[str, Any]) -> str:
    """#5 全自动睡后收入：连续运行 ≥ hours。"""
    # ★ trigger 里存的是小时，而 _duration 吃的是秒 —— 先换算再让它选单位。
    #   （直接写 hours + "小时" 会得到“24 小时”这种硬拼接，
    #    将来若有人配 hours: 0.5 就会变成“0.5 小时”，而 _duration 会给“30 分钟”。）
    hours = _dec(trig.get("hours", 24))
    return f"单个策略连续运行超过 {_duration(hours * 3600 if hours is not None else None)}时解锁"


def _t_strategy_all_tiers(trig: Mapping[str, Any]) -> str:
    """#8 全栈韭菜：指定引擎都跑过 ≥ min_seconds。"""
    tiers = trig.get("tiers") or []
    if isinstance(tiers, (list, tuple, set, frozenset)) and tiers:
        tier_text = "、".join(str(t) for t in tiers)
    else:
        tier_text = "全部"
    return (
        f"{tier_text} 引擎都创建过策略且各自运行超过 "
        f"{_duration(trig.get('min_seconds', 60))}时解锁"
    )


def _t_strategy_deposit_large(trig: Mapping[str, Any]) -> str:
    """#6 火力不足恐惧症：单次入金 ≥ min_amount。"""
    return f"单次给策略池入金超过 {_money(trig.get('min_amount'))}点时解锁"


def _t_strategy_profit_after_ruin(trig: Mapping[str, Any]) -> str:
    """#10 肉身布吉，赛博深圳。"""
    outcomes = trig.get("outcomes") or ["buji", "rooftop"]
    labels = {
        "buji": "离开鹏城实验（布吉）",
        "rooftop": "上天台",
        "stay": "留在深圳实验",
    }
    if isinstance(outcomes, (list, tuple, set, frozenset)) and outcomes:
        outcome_text = "或".join(labels.get(str(o), str(o)) for o in outcomes)
    else:
        outcome_text = "离开鹏城实验或上天台"
    return f"主账户{outcome_text}时，仍有策略在运行且盈利解锁"


def _t_strategy_hedge_both_losing(trig: Mapping[str, Any]) -> str:
    """#11 顶级对冲。"""
    return "手动仓与策略仓方向相反、且两边同时亏损时解锁"


def _t_strategy_pause_before_black_swan(trig: Mapping[str, Any]) -> str:
    """#12 我早有预料。"""
    seconds = trig.get("seconds", 60)
    return f"黑天鹅事件触发前 {_duration(seconds)}内手动暂停策略时解锁"


#: type → 文案生成器。**必须与 `ACHIEVEMENT_TRIGGER_TYPES`（42 个）完全一致**。
_DESCRIBERS: Dict[str, Callable[[Mapping[str, Any]], str]] = {
    "liquidation": _t_liquidation,
    "rooftop": _t_rooftop,
    "liquidation_within": _t_liquidation_within,
    "director_liquidate": _t_director_liquidate,
    "insert_liquidation": _t_insert_liquidation,
    "loan": _t_loan,
    "loan_repay_within": _t_loan_repay_within,
    "interest_over_principal": _t_interest_over_principal,
    "negative": _t_negative,
    "balance_double": _t_balance_double,
    "balance_zero": _t_balance_zero,
    "profit_pct": _t_profit_pct,
    "loss_pct": _t_loss_pct,
    "daily_profit_pct": _t_daily_profit_pct,
    "daily_loss_pct": _t_daily_loss_pct,
    "win_streak": _t_win_streak,
    "loss_streak": _t_loss_streak,
    "loss_pct_continue": _t_loss_pct_continue,
    "reopen_within": _t_reopen_within,
    "reset": _t_reset,
    "reset_3_no_buji_no_rooftop": _t_reset_3_stay,
    "reset_3_all_buji": _t_reset_3_buji,
    "reset_3_all_rooftop": _t_reset_3_rooftop,
    "leverage": _t_leverage,
    "leverage_win": _t_leverage_win,
    "leverage_loss": _t_leverage_loss,
    "sell_lowest_3": _t_sell_lowest_3,
    "buy_highest_3": _t_buy_highest_3,
    "stable_loss_10": _t_stable_loss_10,
    "no_trade_1h": _t_no_trade_1h,
    "trade_4h": _t_trade_4h,
    "trade_2_5am": _t_trade_2_5am,
    "news_loss": _t_news_loss,
    "news_reverse_win": _t_news_reverse_win,

    # ---- AI 量化（2026-10-18，A303）----
    "strategy_ai_cost_vs_pnl": _t_strategy_ai_cost_vs_pnl,
    "strategy_status": _t_strategy_status,
    "strategy_running_hours": _t_strategy_running_hours,
    "strategy_all_tiers": _t_strategy_all_tiers,
    "strategy_deposit_large": _t_strategy_deposit_large,
    "strategy_profit_after_ruin": _t_strategy_profit_after_ruin,
    "strategy_hedge_both_losing": _t_strategy_hedge_both_losing,
    "strategy_pause_before_black_swan": _t_strategy_pause_before_black_swan,
}

# ---------------------------------------------------------------------------
# 导入期自检（与 services/achievement.py 的 handler 自检是同一套做法）
# ---------------------------------------------------------------------------
# 为什么必须在**导入期**炸而不是运行时兜底：
#   若 constants 新增了一个 type 而这里忘了写文案，玩家会看到一句
#   「达成特定条件」—— 界面上完全看不出哪里坏了。这正是本项目最忌讳的
#   「数据在写、只缺出口」那类**静默失效**。
#   导入期炸 = 开发期立刻可见（任何 import 本模块的代码都会崩，包括种子脚本与测试）。
_missing_describers = ACHIEVEMENT_TRIGGER_TYPES - set(_DESCRIBERS)
if _missing_describers:  # pragma: no cover - 属于编码错误，应在开发期暴露
    raise RuntimeError(
        f"成就 trigger.type 缺少条件文案：{sorted(_missing_describers)}"
        "（constants.ACHIEVEMENT_TRIGGER_TYPES 与 _DESCRIBERS 必须一一对应）"
    )

_extra_describers = set(_DESCRIBERS) - ACHIEVEMENT_TRIGGER_TYPES
if _extra_describers:  # pragma: no cover - 属于编码错误，应在开发期暴露
    raise RuntimeError(
        f"条件文案里有白名单之外的 trigger.type：{sorted(_extra_describers)}"
        "（可能是 constants 删了 type 而这里没删）"
    )


# ===========================================================================
# 对外接口
# ===========================================================================
def describe_condition(trigger: Optional[Mapping[str, Any]]) -> str:
    """把一条 trigger 翻译成中文解锁条件。**永不抛异常**。

    :param trigger: 成就定义里的 trigger，如 ``{"type": "liquidation", "count": 1}``
    :return: 人类可读的中文，如「第一次爆仓时解锁」；
             未知 / 非法 trigger 返回 ``CONDITION_FALLBACK_TEXT``（「达成特定条件」）

    处理顺序：
      1) 空 / 非 Mapping → 兜底
      2) 没有 type（或 type 为空）→ 兜底
      3) type 不在 _DESCRIBERS（脏数据 / 版本不同步）→ 兜底
      4) 交给生成器；生成器**理论上不会抛**（内部全是 `_plain` 系列兜底），
         但这里仍然 try/except 一次 —— 成就条件文案绝不能把读取列表的接口打挂。
    """
    if not trigger or not isinstance(trigger, Mapping):
        return CONDITION_FALLBACK_TEXT

    trigger_type = trigger.get("type")
    if not trigger_type:
        return CONDITION_FALLBACK_TEXT

    describer = _DESCRIBERS.get(str(trigger_type))
    if describer is None:
        return CONDITION_FALLBACK_TEXT

    try:
        text = describer(trigger)
    except Exception:  # noqa: BLE001 - 文案生成失败不该影响接口
        return CONDITION_FALLBACK_TEXT

    return text or CONDITION_FALLBACK_TEXT


def condition_text_for(
    trigger: Optional[Mapping[str, Any]],
    *,
    hidden: bool,
    unlocked: bool,
) -> Optional[str]:
    """按「是否隐藏 / 是否已解锁」给出该下发的条件文案（``None`` 表示「???」）。

    规则（本轮需求）：
      · 已解锁的成就（**含隐藏成就**）→ 正常显示完整条件
      · 未解锁的普通成就（hidden=False）→ 也显示完整条件
      · **未解锁的隐藏成就**（hidden=True）→ 返回 ``None``，前端显示「???」

    ⚠️ 注意 `None` 与 `CONDITION_FALLBACK_TEXT` 的语义差别：
      · ``None``  = 「玩家不该看到」（隐藏成就未解锁）
      · 兜底文案 = 「该看到，但这台服务器翻不出来」（脏数据）
      两者混用会让隐藏成就在未解锁时显示「达成特定条件」，等于泄露了「它有条件」。
    """
    if hidden and not unlocked:
        return None
    return describe_condition(trigger)
